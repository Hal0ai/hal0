// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { askerOf, type GalleryItem } from '../api'
import { GalleryTab } from '../GalleryTab'
import { IMAGE_LIST } from '../../../mocks/v2/image'
import { stubImage, type Call } from './helpers'

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})
const mountGallery = async (over: Record<string, unknown> = {}, fail: string[] = []) => {
  const calls: Call[] = []
  restore.push(stubImage(over, fail, calls))
  const m = mount(<GalleryTab />)
  await waitForDom(() => m.container.querySelector('.im-thumb, .u-empty') !== null, 'the gallery')
  return { m, calls }
}
const thumbs = (m: ReturnType<typeof mount>) => m.container.querySelectorAll('.im-thumb')
const openFirst = async (m: ReturnType<typeof mount>) => {
  await act(async () => {
    ;(thumbs(m)[0] as HTMLButtonElement).click()
  })
}
const byLabel = (label: string) => document.querySelector(`[aria-label="${label}"]`) as HTMLButtonElement

describe('image gallery', () => {
  test('test_asker_reads_you_unknown_or_the_agent_name', () => {
    const item = (o: Partial<GalleryItem>) => ({ ...IMAGE_LIST.items[0], ...o }) as GalleryItem
    expect(askerOf(item({ asker_kind: 'operator' }))).toBe('you')
    expect(askerOf(item({ asker_kind: 'agent', agent: 'scout' }))).toBe('scout')
    expect(askerOf(item({ asker_kind: 'unknown', agent: null }))).toBe('unknown')
  })
  test('test_agent_filter_lists_agents_you_and_unknown', async () => {
    const mk = (name: string, o: Partial<GalleryItem>) => ({ ...IMAGE_LIST.items[0], name, ...o })
    const items = [
      mk('b1', { asker_kind: 'agent', agent: 'scout' }),
      mk('b2', { asker_kind: 'agent', agent: 'writer' }),
      mk('b3', { asker_kind: 'operator', agent: null }),
      mk('b4', { asker_kind: 'unknown', agent: null }),
    ]
    const { m } = await mountGallery({ 'GET /api/images': { items, total: 4, limit: 24, offset: 0 } })
    await waitForDom(() => m.container.querySelectorAll('select[aria-label="Agent filter"] option').length > 1, 'the agent options')
    const labels = Array.from(m.all('select[aria-label="Agent filter"] option')).map((o) => o.textContent)
    expect(labels).toEqual(['All agents', 'scout', 'writer', 'You', 'Unknown'])
    m.unmount()
  })
  test('test_detail_hides_rows_without_a_value', async () => {
    const item = { ...IMAGE_LIST.items[0], seed: null, steps: null }
    const { m } = await mountGallery({ 'GET /api/images': { items: [item], total: 1, limit: 24, offset: 0 } })
    await openFirst(m)
    const text = document.body.textContent ?? ''
    expect(text).not.toContain('Seed')
    expect(text).not.toContain('Steps')
    expect(text).toContain('Model')
    m.unmount()
  })
  test('test_grid_shows_a_thumbnail_per_image', async () => {
    const { m } = await mountGallery()
    expect(thumbs(m)).toHaveLength(3)
    m.unmount()
  })
  test('test_empty_says_how_to_make_one', async () => {
    const { m } = await mountGallery({ 'GET /api/images': { items: [], total: 0, limit: 24, offset: 0 } })
    expect(m.container.textContent).toContain('No images yet. Render one on the Generate tab.')
    expect(Array.from(m.all('button')).some((b) => b.textContent === 'Go to Generate')).toBe(true)
    m.unmount()
  })
  test('test_error_shows_retry', async () => {
    restore.push(stubImage({}, ['GET /api/images']))
    const m = mount(<GalleryTab />)
    await waitForDom(() => m.container.textContent?.includes('Retry') === true, 'the retry')
    m.unmount()
  })
  test('test_load_more_shows_while_more_remain', async () => {
    const { m } = await mountGallery({ 'GET /api/images': { ...IMAGE_LIST, total: 50 } })
    expect(Array.from(m.all('button')).some((b) => b.textContent === 'Load more')).toBe(true)
    m.unmount()
  })
  test('test_model_filter_sends_the_model', async () => {
    const { m, calls } = await mountGallery()
    await waitForDom(() => m.container.querySelectorAll('select[aria-label="Model filter"] option').length > 1, 'the filter options')
    const sel = m.q('select[aria-label="Model filter"]') as HTMLSelectElement
    await act(async () => {
      sel.value = 'sdxl'
      sel.dispatchEvent(new Event('change', { bubbles: true }))
      await new Promise((r) => setTimeout(r, 30))
    })
    expect(calls.some((c) => c.path === '/api/images')).toBe(true)
    m.unmount()
  })
  test('test_detail_shows_prompt_and_who_asked', async () => {
    const { m } = await mountGallery()
    await openFirst(m)
    const text = document.body.textContent ?? ''
    expect(text).toContain('a cat in a hat')
    expect(text).toContain('You')
    expect(text).toContain('flux-schnell')
    m.unmount()
  })
  test('test_delete_asks_then_deletes', async () => {
    const { m, calls } = await mountGallery()
    await openFirst(m)
    await act(async () => byLabel('Delete image').click())
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await act(async () => {
      ;(document.querySelector('[role=dialog] .u-btn-danger') as HTMLButtonElement).click()
      await new Promise((r) => setTimeout(r, 30))
    })
    expect(calls).toContainEqual({ method: 'DELETE', path: '/api/images/a1' })
    m.unmount()
  })
  test('test_delete_error_does_not_crash', async () => {
    const { m, calls } = await mountGallery({}, ['DELETE /api/images/a1'])
    await openFirst(m)
    await act(async () => byLabel('Delete image').click())
    await act(async () => {
      ;(document.querySelector('[role=dialog] .u-btn-danger') as HTMLButtonElement).click()
      await new Promise((r) => setTimeout(r, 30))
    })
    expect(calls.filter((c) => c.method === 'DELETE')).toHaveLength(1)
    expect(thumbs(m)).toHaveLength(3)
    m.unmount()
  })
  test('test_copy_prompt_writes_to_the_clipboard', async () => {
    const written: string[] = []
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (t: string) => void written.push(t) } })
    const { m } = await mountGallery()
    await openFirst(m)
    await act(async () => {
      byLabel('Copy prompt').click()
      await new Promise((r) => setTimeout(r, 10))
    })
    expect(written).toEqual(['a cat in a hat'])
    m.unmount()
  })
})
