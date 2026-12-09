// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { IMAGE_STATUS } from '../../../mocks/v2/image'
import { pageState, type ComfyStatus } from '../api'
import { IMAGE_TABS, ImageView } from '../ImageView'
import { MonitorTab } from '../MonitorTab'
import { stubImage, type Call } from './helpers'

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})
const st = (over: Partial<ComfyStatus>): ComfyStatus => ({ ...(IMAGE_STATUS as ComfyStatus), ...over })

const mountMonitor = async (over: Record<string, unknown> = {}, fail: string[] = []) => {
  const calls: Call[] = []
  restore.push(stubImage(over, fail, calls))
  const m = mount(<MonitorTab />)
  await waitForDom(() => m.all('.u-kv-row').length > 0, 'the engine card')
  return { m, calls }
}
const press = async (m: ReturnType<typeof mount>, label: string) => {
  await act(async () => {
    ;(m.q(`[aria-label="${label}"]`) as HTMLButtonElement).click()
    await new Promise((r) => setTimeout(r, 20))
  })
}

describe('image monitor', () => {
  test('test_page_state_covers_idle_rendering_waiting_down_starting', () => {
    expect(pageState(st({}))).toBe('idle')
    expect(pageState(st({ engine: 'generating', queue: { running: 1, pending: 0 } }))).toBe('rendering')
    expect(pageState(st({ queue: { running: 0, pending: 2 } }))).toBe('waiting')
    expect(pageState(st({ engine: 'stopped', reachable: false }))).toBe('down')
    expect(pageState(st({ engine: 'starting', reachable: false }))).toBe('starting')
  })
  test('test_stopped_engine_says_why_and_disables_cancel', async () => {
    const { m } = await mountMonitor({ 'GET /api/comfyui/status': st({ engine: 'stopped', reachable: false, container: { name: 'c', state: 'absent' } }) })
    expect(m.container.textContent).toContain('Stopped. The image engine is not running; it starts when you render.')
    const b = m.q('[aria-label="Cancel render"]') as HTMLButtonElement
    expect(b.disabled || b.getAttribute('aria-disabled') === 'true').toBe(true)
    m.unmount()
  })
  test('test_starting_engine_says_why', async () => {
    const { m } = await mountMonitor({ 'GET /api/comfyui/status': st({ engine: 'starting', reachable: false }) })
    expect(m.container.textContent).toContain('Starting. The container is up')
    m.unmount()
  })
  test('test_idle_shows_counts_and_no_handover', async () => {
    const { m } = await mountMonitor()
    expect(m.container.textContent).toContain('ComfyUI ready')
    expect(m.container.querySelector('.u-banner')).toBeNull()
    m.unmount()
  })
  test('test_handover_lists_paused_slots_only_in_generation', async () => {
    const live = st({ mode: 'generation', engine: 'generating', queue: { running: 1, pending: 0 }, arbiter: { ...IMAGE_STATUS.arbiter, saved_llm_slots: ['fast', 'code'] } })
    const { m } = await mountMonitor({ 'GET /api/comfyui/status': live })
    expect(m.container.textContent).toContain('fast, code')
    m.unmount()
  })
  test('test_cancel_posts_to_the_cancel_route', async () => {
    const busy = st({ engine: 'generating', queue: { running: 1, pending: 0 } })
    const { m, calls } = await mountMonitor({ 'GET /api/comfyui/status': busy })
    await press(m, 'Cancel render')
    expect(calls).toContainEqual({ method: 'POST', path: '/api/comfyui/render/cancel' })
    m.unmount()
  })
  test('test_cancel_error_does_not_crash', async () => {
    const busy = st({ engine: 'generating', queue: { running: 1, pending: 0 } })
    const { m, calls } = await mountMonitor({ 'GET /api/comfyui/status': busy }, ['POST /api/comfyui/render/cancel'])
    await press(m, 'Cancel render')
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    expect(m.q('[aria-label="Restart ComfyUI"]')).toBeTruthy()
    m.unmount()
  })
  test('test_restart_posts_to_the_restart_route', async () => {
    const { m, calls } = await mountMonitor()
    await press(m, 'Restart ComfyUI')
    expect(calls).toContainEqual({ method: 'POST', path: '/api/comfyui/restart' })
    m.unmount()
  })
  test('test_restart_error_does_not_crash', async () => {
    const { m, calls } = await mountMonitor({}, ['POST /api/comfyui/restart'])
    await press(m, 'Restart ComfyUI')
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    m.unmount()
  })
  test('test_status_error_shows_retry', async () => {
    restore.push(stubImage({}, ['GET /api/comfyui/status']))
    const m = mount(<MonitorTab />)
    await waitForDom(() => m.container.textContent?.includes('Retry') === true, 'the retry')
    m.unmount()
  })
  test('test_tab_strip_lists_all_four_tabs', () => {
    restore.push(stubImage())
    expect(IMAGE_TABS).toEqual(['generate', 'gallery', 'models', 'monitor'])
    const m = mount(<ImageView route={{ area: 'image', params: {} }} />)
    expect(m.all('[role=tab]').map((t) => t.textContent)).toEqual(['Generate', 'Gallery', 'Models', 'Monitor'])
    m.unmount()
  })
})
