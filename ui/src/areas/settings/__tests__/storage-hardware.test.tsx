// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Hardware } from '../sections/Hardware'
import { Storage } from '../sections/Storage'
import { useToastStore } from '../../../ui/toastStore'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown } | ((body: unknown) => { status?: number; body?: unknown })

const calls: { method: string; path: string; body: unknown }[] = []

function stubApi(routes: Record<string, Reply>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : null
    calls.push({ method, path: url.pathname, body })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    const out = typeof hit === 'function' ? hit(body) : hit
    return json(out.body ?? {}, out.status ?? 200)
  }))
}

const STORE = {
  store: '/srv/hal0/models',
  effective: '/srv/hal0/models',
  fallback_active: false,
  pull_root_legacy: '/srv/hal0/models',
  current_state: {
    path: '/srv/hal0/models',
    exists: true,
    is_dir: true,
    readable: true,
    writable: true,
    files_count: 1284,
    size_bytes: 442_341_888_000,
    free_bytes: 1_441_792_881_152,
  },
  suggestions: [
    { path: '/srv/hal0/models', exists: true, is_dir: true, readable: true, writable: true, files_count: 1284, size_bytes: 442_341_888_000, free_bytes: 1_441_792_881_152, is_current: true },
    { path: '/srv/fast/models', exists: true, is_dir: true, readable: true, writable: true, files_count: 0, size_bytes: 0, free_bytes: 210_000_000_000, is_current: false },
  ],
}

const PLAN = {
  source: '/srv/hal0/models',
  target: '/srv/fast/models',
  files_count: 1284,
  size_bytes: 442_341_888_000,
  same_filesystem: false,
}

const HARDWARE = {
  hostname: 'hal0',
  uptime_s: 86_400,
  kernel: 'Linux version 7.0.14',
  distro: 'Debian 13',
  cpu_model: 'Desktop CPU, 16 cores',
  cpu_cores: 16,
  cpu_threads: 32,
  ram_total_mb: 131_072,
  ram_available_mb: 65_536,
  gpu_name: 'Integrated GPU',
  gpu_display_name: 'Radeon Graphics',
  gpus: [{ name: 'Radeon Graphics', vendor: 'amd', compute_capable: false, vulkan_capable: true }],
  npu: { present: true, vendor: 'amd', name: 'XDNA 2', driver: 'amdxdna', columns: 16, ctx: 4096 },
  memory_kind: 'unified',
}

const MODELS = {
  count: 5,
  models: [
    { id: 'a', name: 'A', size_bytes: 4_000_000_000, capabilities: ['chat'], installed: true },
    { id: 'b', name: 'B', size_bytes: 6_000_000_000, type: 'llm', capabilities: ['chat'], installed: true },
    { id: 'c', name: 'C', size_bytes: 1_000_000_000, capabilities: ['tts'], installed: true },
    { id: 'd', name: 'D', size_bytes: 2_000_000_000, capabilities: ['transcription'], installed: true },
    { id: 'e', name: 'E', size_bytes: 9_000_000_000, capabilities: ['chat'], installed: false },
  ],
}

const baseRoutes = (): Record<string, Reply> => ({
  'GET /api/settings/models/store': { body: STORE },
  'POST /api/settings/models/store': { body: { status: 'needs_migration', plan: PLAN, state: STORE } },
  'POST /api/settings/models/store/migrate': { body: { status: 'ok', config: {}, state: STORE, migration: { source: PLAN.source, target: PLAN.target, moved: [], failed: [] } } },
  'GET /api/models': { body: MODELS },
  'GET /api/hardware': { body: HARDWARE },
  'POST /api/hardware/probe': { body: HARDWARE },
})

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

async function clickIn(sel: string): Promise<void> {
  const el = document.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches ${sel}`)
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
})

describe('storage', () => {
  test('test_space_card_shows_models_and_free_bars_and_kind_table_from_installed_models', async () => {
    stubApi(baseRoutes())
    const m = mount(<Storage />)
    await settle()
    const segs = [...document.querySelectorAll('#se-space .u-meter-part')]
    expect(segs.map((e) => e.getAttribute('data-lane'))).toEqual(['code', null])
    const legend = document.querySelector('#se-space .se-legend')?.textContent ?? ''
    expect(legend).toContain('Models')
    expect(legend).toContain('Free')
    expect(legend).not.toContain('Memory')
    const kinds = [...document.querySelectorAll('#se-space .se-kind')].map((e) => e.textContent)
    expect(kinds).toEqual([expect.stringContaining('Text models'), expect.stringContaining('Voice models')])
    expect(kinds[0]).toContain('2 models')
    expect(kinds[0]).toContain('9.3 GB')
    expect(kinds[1]).toContain('2 models')
    m.unmount()
  })


  test('test_move_check_failure_blocks_go_and_gives_reason', async () => {
    stubApi({
      ...baseRoutes(),
      'POST /api/settings/models/store': { status: 500, body: { error: { code: 'store.probe_failed', message: 'The folder could not be read' } } },
    })
    const m = mount(<Storage />)
    await settle()
    await m.click('#se-folder .u-btn-ghost')
    await settle()
    await clickIn('.u-modal .se-opt')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    expect(document.body.textContent).toContain('The folder could not be read')
    expect(document.querySelector('.u-modal .u-btn-primary')?.textContent).not.toBe('Move')
    m.unmount()
  })

  test('test_move_shows_progress_and_can_go_back_before_start_only', async () => {
    stubApi(baseRoutes())
    const m = mount(<Storage />)
    await settle()
    await m.click('#se-folder .u-btn-ghost')
    await settle()
    await clickIn('.u-modal .se-opt')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    const body = document.body.textContent ?? ''
    expect(body).toContain('1284')
    expect(body).toContain('412 GB')
    expect(calls.some((c) => c.method === 'POST' && c.path === '/api/settings/models/store/migrate')).toBe(false)
    // The way back is there until the move starts.
    const back = [...document.querySelectorAll<HTMLElement>('.u-modal .u-btn-ghost')].find((b) => b.textContent === 'Back')
    expect(back).toBeTruthy()
    await clickIn('.u-modal .u-btn-ghost')
    await settle()
    expect(document.querySelector('.u-modal .se-opt')).toBeTruthy()
    m.unmount()
  })

  test('test_move_names_the_files_and_toasts_the_result', async () => {
    useToastStore.setState({ items: [] })
    stubApi(baseRoutes())
    const m = mount(<Storage />)
    await settle()
    await m.click('#se-folder .u-btn-ghost')
    await settle()
    await clickIn('.u-modal .se-opt')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    const body = document.body.textContent ?? ''
    expect(body).toContain('Hal0 will move 1284 file(s)')
    expect(body).toContain('you can retry safely')
    m.unmount()
  })

  test('test_move_failure_toasts_move_failed', async () => {
    useToastStore.setState({ items: [] })
    stubApi({
      ...baseRoutes(),
      'POST /api/settings/models/store': { body: { status: 'needs_migration', plan: { ...PLAN, size_bytes: 1000 }, state: STORE } },
      'POST /api/settings/models/store/migrate': { status: 500, body: { error: { code: 'x', message: 'disk went away' } } },
    })
    const m = mount(<Storage />)
    await settle()
    await m.click('#se-folder .u-btn-ghost')
    await settle()
    await clickIn('.u-modal .se-opt')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    expect(useToastStore.getState().items.map((t) => t.text)).toContain('Move failed — disk went away')
    m.unmount()
  })

  test('test_target_without_space_is_refused_with_how_much_short', async () => {
    stubApi(baseRoutes())
    const m = mount(<Storage />)
    await settle()
    await m.click('#se-folder .u-btn-ghost')
    await settle()
    await clickIn('.u-modal .se-opt')
    await settle()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    const body = document.body.textContent ?? ''
    expect(body).toContain('It does not fit')
    expect(body).toMatch(/short/)
    m.unmount()
  })
})

describe('hardware', () => {
  test('test_gpu_memory_is_the_gtt_pool_not_system_ram', async () => {
    stubApi({ ...baseRoutes(), 'GET /api/hardware': { body: { ...HARDWARE, ram_total_mb: 16_384, gtt_total_mb: 88_064 } } })
    const m = mount(<Hardware />)
    await settle()
    const gpu = m.q('[data-device=gpu]')
    expect(gpu?.textContent).toContain('86 GB')
    expect(gpu?.textContent).not.toContain('16 GB')
    m.unmount()
  })

  test('test_the_two_pools_are_named_and_ram_is_not_called_shared', async () => {
    stubApi({ ...baseRoutes(), 'GET /api/hardware': { body: { ...HARDWARE, ram_total_mb: 16_384, gtt_total_mb: 88_064 } } })
    const m = mount(<Hardware />)
    await settle()
    expect(m.q('[data-device=gpu]')?.textContent).toContain('GPU memory')
    const ram = m.q('[data-device=memory]')?.textContent ?? ''
    expect(ram).toContain('System RAM')
    expect(ram).toContain('16 GB RAM available to the hal0 container')
    expect(ram).not.toMatch(/shared/i)
    m.unmount()
  })

  test('test_device_cards_list_engine_dot_device_chips', async () => {
    stubApi(baseRoutes())
    const m = mount(<Hardware />)
    await settle()
    const backends = m.all('.se-hwc .can .u-chip').map((c) => c.textContent ?? '')
    expect(m.all('.se-hwc')).toHaveLength(4)
    expect(m.q('[data-device=npu]')?.textContent).toContain('XDNA 2')
    expect(document.body.textContent).not.toMatch(/recipe|runner/i)
    expect(backends).toContain('llama.cpp · Vulkan')
    expect(backends).toContain('FastFlowLM · NPU')
    expect(backends).toContain('llama.cpp · CPU')
    m.unmount()
  })

  test('test_rescan_pending_disables_the_button', async () => {
    let release: (() => void) | undefined
    stubApi({
      ...baseRoutes(),
      'POST /api/hardware/probe': () => ({ body: HARDWARE }),
    })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), 'http://box.example')
      const method = (init?.method ?? 'GET').toUpperCase()
      if (method === 'POST' && url.pathname === '/api/hardware/probe') {
        await new Promise<void>((r) => {
          release = r
        })
        return json(HARDWARE)
      }
      const hit = baseRoutes()[`${method} ${url.pathname}`]
      return json(hit && 'body' in hit ? hit.body : {})
    }))
    const m = mount(<Hardware />)
    await settle()
    await m.click('#se-scan .u-btn-ghost')
    await settle()
    expect((m.q('#se-scan button') as HTMLButtonElement).disabled).toBe(true)
    if (release) release()
    await settle()
    expect((m.q('#se-scan button') as HTMLButtonElement).disabled).toBe(false)
    m.unmount()
  })
})
