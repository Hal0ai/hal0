// @vitest-environment happy-dom
// The NPU array band: the AIE grid, the activity chart and the lane rows, ported from the 1.9
// npu-array-band, npu-activity and npu-tabs tests onto the 2.0 shell.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount, type Mounted } from '../../../test/mount'
import { NpuBand } from '../NpuBand'
import { NpuTab } from '../NpuTab'
import { npuSlotsOf } from '../npuSlots'

let m: Mounted | null = null
const all = [0, 1, 2, 3, 4, 5, 6, 7]
const occ = (extra: Record<string, unknown> = {}) => ({
  present: true,
  cols_total: 8,
  cols_used: 8,
  columns_available: true,
  slots: [
    { name: 'flm', engine: 'flm', state: 'serving', cols: [0, 1, 2, 3], model: 'gemma4-it:e4b', last_used_age_s: 3 },
    { name: 'flm-stt', engine: 'flm', state: 'ready', cols: [0, 1, 2, 3], served_by: 'flm', model: 'whisper-v3:turbo' },
    { name: 'npu-gguf', engine: 'xdna', state: 'idle', cols: [4, 5, 6, 7], model: 'qwen3-4b', last_used_age_s: 90 },
  ],
  ...extra,
})
const raw = [
  { name: 'flm', type: 'llm', device: 'npu', status: 'serving', metrics: { toks: 18.2 } },
  { name: 'npu-gguf', type: 'llm', binary: 'xdna', device: 'npu', status: 'idle', metrics: { toks: 0 } },
]
const lane = { tps: [0, 4, 8, 6], peak_tps: 8, tokens: 400, requests: 3, errors: 1, ttft_p50_ms: 410 }
const activity = (over: Record<string, unknown> = {}) => ({ window: '15m', bucket_s: 15, fleet: { npu_util: [0.2, 0.9] }, slots: { flm: lane }, ...over })
const band = (o: unknown, hw: unknown = {}, act: unknown = activity()) => {
  m = mount(<NpuBand occ={o as never} hw={hw as never} slots={npuSlotsOf(raw)} onFix={vi.fn()} />, { queryData: [[['stats', 'activity', '15m'], act]] })
}
const q = (id: string): HTMLElement | null => m?.container.querySelector(`[data-testid="${id}"]`) ?? null

beforeEach(() => {
  // The reads a refetch makes answer with what the tests seed.
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = String(url)
    const body = u.endsWith('/api/npu/occupancy') ? occ() : u.endsWith('/api/slots') ? raw : u.includes('/api/stats/activity') ? activity() : {}
    return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })
  }))
})
afterEach(() => {
  m?.unmount()
  m = null
  vi.unstubAllGlobals()
})

describe('the AIE grid', () => {
  test('two holders share the array: the grid says so and parts name them', () => {
    band(occ())
    expect(q('aie-grid')?.getAttribute('data-shared')).toBe('true')
    expect(q('npu-array-foot')?.textContent).toContain('time-sliced')
    expect(m?.container.querySelectorAll('.u-aie-tile')).toHaveLength(32)
    const parts = [...m!.container.querySelectorAll('.u-aie-part')].map((p) => p.textContent)
    expect(parts).toEqual(['flm · 4c', 'npu-gguf · 4c'])
    expect(m?.container.querySelectorAll('.u-aie-active')).toHaveLength(16)
    expect(m?.container.querySelectorAll('.u-aie-claimed')).toHaveLength(16)
  })

  test('one holder is not shared, and free columns say free', () => {
    band(occ({ slots: [{ name: 'flm', engine: 'flm', state: 'idle', cols: [0, 1] }] }))
    expect(q('aie-grid')?.getAttribute('data-shared')).toBe('false')
    expect(q('npu-array-foot')?.textContent).not.toContain('time-sliced')
    expect([...m!.container.querySelectorAll('.u-aie-part')].map((p) => p.textContent)).toEqual(['flm · 2c', 'free'])
  })

  test('a reading that cannot see the columns greys the grid', () => {
    band(occ({ columns_available: false, slots: [] }))
    expect(m?.container.querySelector('.u-aie-off')).not.toBeNull()
    expect(q('aie-grid')?.getAttribute('aria-label')).toBe('columns not reported')
  })

  test('the gauge reads the duty and the stats the columns and throughput', () => {
    band(occ(), { npu_util: 0.42 })
    expect(m?.container.querySelector('.u-gauge')?.textContent).toContain('42%')
    expect(m?.text()).toContain('8/8')
    expect(m?.text()).toContain('18.2')
  })
})

describe('banners', () => {
  test('the shared warning shows its text, and nothing when null', () => {
    band(occ({ shared_warning: 'flm and npu-gguf share the array' }))
    expect(m?.text()).toContain('flm and npu-gguf share the array')
    m?.unmount()
    band(occ({ shared_warning: null }))
    expect(m?.container.querySelector('.u-banner')).toBeNull()
  })

  test('a non-turbo power mode with an xdna slot up warns and links to Engines', async () => {
    const onFix = vi.fn()
    m = mount(<NpuBand occ={occ() as never} hw={{ npu_pmode: 'default' } as never} slots={npuSlotsOf(raw)} onFix={onFix} />, { queryData: [[['stats', 'activity', '15m'], activity()]] })
    expect(m.text()).toContain('The host power mode is not turbo.')
    expect(m.text()).toContain('(default)')
    const fix = [...m.container.querySelectorAll('button')].find((b) => b.textContent === 'How to fix')
    await act(async () => { fix?.click() })
    expect(onFix).toHaveBeenCalled()
  })

  test('no warning for turbo, an unknown mode, or no xdna slot up', () => {
    band(occ(), { npu_pmode: 'turbo' })
    expect(m?.container.querySelector('.u-banner')).toBeNull()
    m?.unmount()
    band(occ(), {})
    expect(m?.container.querySelector('.u-banner')).toBeNull()
    m?.unmount()
    band(occ({ slots: [{ name: 'flm', engine: 'flm', state: 'idle', cols: [0] }] }), { npu_pmode: 'default' })
    expect(m?.container.querySelector('.u-banner')).toBeNull()
  })
})

describe('the activity chart and lane rows', () => {
  test('one band per lane that moved tokens; the chart opens on 15m and the switch moves the window', async () => {
    band(occ(), {}, activity({ slots: { flm: lane, 'npu-gguf': { ...lane, tps: [1, 1, 1, 1] }, 'flm-stt': { ...lane, tps: [0, 0, 0, 0] } } }))
    expect([...m!.container.querySelectorAll('.u-chart-plot [data-lane]')].map((g) => g.getAttribute('data-lane'))).toEqual(['flm', 'npu-gguf'])
    expect(m?.container.querySelector('.u-chart-empty')).toBeNull()
    expect([...m!.container.querySelectorAll('.u-seg-opt')].find((b) => b.getAttribute('aria-pressed') === 'true')?.textContent).toBe('15m')
    await act(async () => { ([...m!.container.querySelectorAll('.u-seg-opt')].find((b) => b.textContent === '1h') as HTMLElement).click() })
    expect([...m!.container.querySelectorAll('.u-seg-opt')].find((b) => b.getAttribute('aria-pressed') === 'true')?.textContent).toBe('1h')
  })

  test('an empty window says so', () => {
    band(occ(), {}, activity({ slots: {} }))
    expect(m?.container.querySelector('.u-chart-empty')?.textContent).toBe('No NPU traffic in this window.')
  })

  test('rows come from the activity payload and show a dash without it; the anchor STT row shares its process', () => {
    band(occ())
    const rows = [...m!.container.querySelectorAll('.u-list-row:not(.u-list-head)')].map((r) => r.textContent ?? '')
    expect(rows).toHaveLength(3)
    const flm = rows.find((r) => r.startsWith('flm') && !r.startsWith('flm-stt')) ?? ''
    for (const part of ['18.2', '8.0', '3 · 1 err', '410 ms', 'now', 'FLM']) expect(flm).toContain(part)
    expect(rows.find((r) => r.startsWith('flm-stt'))).toContain('shares flm')
    const ggml = rows.find((r) => r.startsWith('npu-gguf')) ?? ''
    expect(ggml).toContain('ggml-xdna')
    expect(ggml).toContain('4 · shared')
  })

  test('the duty strip shows only when the sampler has readings', () => {
    band(occ())
    expect(m?.container.querySelector('.u-chart-strip')?.children).toHaveLength(2)
    m?.unmount()
    band(occ(), {}, activity({ fleet: { npu_util: [null, null] } }))
    expect(m?.container.querySelector('.u-chart-strip')).toBeNull()
  })

  test('a lane that is down has no row', () => {
    band(occ({ slots: [{ name: 'npu-gguf', engine: 'xdna', state: 'offline', cols: [] }] }))
    expect(m?.container.querySelectorAll('.u-list-row:not(.u-list-head)')).toHaveLength(0)
  })
})

describe('NpuTab sub-tabs', () => {
  const seed: [string[], unknown][] = [[['npu-occupancy'], occ()], [['npu-hardware'], {}], [['slots'], raw], [['stats', 'activity', '15m'], activity()]]
  const tabs = (): HTMLElement[] => [...m!.container.querySelectorAll<HTMLElement>('[role="tab"]')]

  test('three sub-tabs, Lanes by default, and the route names the one that opens', () => {
    m = mount(<NpuTab />, { queryData: seed })
    expect(tabs().map((t) => t.textContent)).toEqual(['Lanes', 'Models', 'Engines & profiles'])
    expect(tabs()[0].getAttribute('aria-selected')).toBe('true')
    expect(q('npu-array-band')).not.toBeNull()
    m.unmount()
    m = mount(<NpuTab sub="models" />, { queryData: seed })
    expect(tabs()[1].getAttribute('aria-selected')).toBe('true')
    expect(q('npu-array-band')).toBeNull()
  })

  test('clicking a sub-tab rewrites the URL with replaceState and does not add a history entry', async () => {
    const spy = vi.spyOn(window.history, 'replaceState')
    m = mount(<NpuTab />, { queryData: seed })
    await act(async () => { tabs()[2].click() })
    expect(spy).toHaveBeenCalledWith(window.history.state, '', '#slots/npu/engines')
    expect(tabs()[2].getAttribute('aria-selected')).toBe('true')
    spy.mockRestore()
  })

  test('a hash change to another sub-tab moves the tab', async () => {
    m = mount(<NpuTab />, { queryData: seed })
    window.location.hash = '#slots/npu/models'
    await act(async () => { window.dispatchEvent(new HashChangeEvent('hashchange')) })
    expect(tabs()[1].getAttribute('aria-selected')).toBe('true')
    window.location.hash = ''
  })
})
