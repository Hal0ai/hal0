// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { waitForDom } from '../../../test/settle-queries'
import { mount } from '../../../test/mount'
import { PluginCard } from '../PluginCard'
import { NowTab } from '../NowTab'
import { stubEventSource, stubFetch } from './helpers'

const AGENTS = [
  { name: 'hal0', kind: 'hermes-profile', created_at: '2026-12-08T09:00:00Z', grants: { slots: ['agent', 'code', 'fast'], default_slot: 'agent', shared: 'write', private_read: true, private_write: true, tools: [], may_run: [] } },
  { name: 'builder', kind: 'hermes-profile', created_at: '2026-12-08T09:00:00Z', grants: { slots: ['code'], default_slot: 'code', shared: 'read', private_read: true, private_write: false, tools: [], may_run: [] } },
  { name: 'scout', kind: 'hermes-profile', created_at: '2026-12-08T09:00:00Z', grants: { slots: ['agent'], default_slot: 'agent', shared: 'none', private_read: false, private_write: false, tools: [], may_run: [] } },
]

const SLOTS = [
  { name: 'agent', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'ready', metrics: { tokens_per_sec: 31.4, ttft: 420, ctx: 32768 } },
  { name: 'code', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'serving', metrics: { tokens_per_sec: 22.1, ttft: 610, ctx: 65536 } },
  { name: 'fast', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'idle', metrics: { tokens_per_sec: 74.9, ttft: 120, ctx: 16384 } },
  { name: 'img', type: 'llm', device: 'vulkan', model: 'flux1-dev', state: 'offline', metrics: {} },
  { name: 'embed', type: 'embedding', device: 'vulkan', model: 'embed-large-v2', state: 'ready', metrics: { tokens_per_sec: 410, ctx: 8192 } },
]

const ROUTES = {
  '/api/slots': SLOTS,
  '/api/identity/agents': { agents: AGENTS },
  '/api/system-stats': {
    ts: '2026-12-08T09:00:00Z',
    fleet: { gpu_util: 38, vram_bytes: 1, gtt_bytes: 1, power_w: 96, temp_c: 61 },
    slots: [{ slot_id: 'agent', state: 'ready', vram_bytes: 1, inflight: 0, kv_used: 0.2, ts: '2026-12-08T09:00:00Z' }],
  },
  '/api/stats/hardware': { gpu_util: 0.38, cpu_util: 0.22, npu_util: null, gpu_temp_c: 61, memory: { ram: { limit_gb: 64, used_gb: 38, free_gb: 25, source: 'system' } } },
  '/api/stats/power': { gpu_power_w: 96, gpu_temp_c: 61, gpu_sclk_mhz: 1180, cpu_temp_c: 58 },
  '/api/stats/throughput/history': { window_s: 100, bucket_s: 5, samples: [{ ts: 1, total_tps: 31, serving_slots: 1 }] },
  '/api/hardware': { hostname: 'box.example', ram_total_mb: 65536, ram_available_mb: 26112, disk_free_mb: 612000 },
  '/api/services/health': { services: [{ id: 'hermes', name: 'Hermes', up: true, state: 'up', detail: '', url: null, stat: null }] },
  '/api/agents/hal0/plugin-health': { agent: 'hal0', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'degraded' } },
  '/api/agents/builder/plugin-health': { agent: 'builder', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' } },
  '/api/agents/scout/plugin-health': { agent: 'scout', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' } },
}

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const mountNow = async () => {
  restore.push(stubFetch(ROUTES))
  restore.push(stubEventSource().restore)
  const m = mount(<NowTab route={{ area: 'activity', params: {} }} />)
  await waitForDom(() => m.all('.u-list[data-list="serving"] .u-list-row').length > 1, 'the serving rows')
  return m
}

describe('activity now tab', () => {
  test('test_hardware_rows_right_align_values', async () => {
    const m = await mountNow()
    const values = m.all('.u-list[data-list="hardware"] .u-list-row:not(.u-list-head) [data-col="value"]')
    expect(values.length).toBeGreaterThan(0)
    for (const v of values) expect(v.className).toContain('u-list-num')
    m.unmount()
  })

  test('test_serving_row_per_loaded_slot_only', async () => {
    const m = await mountNow()
    const rows = m.all('.u-list[data-list="serving"] .u-list-row:not(.u-list-head)')
    expect(rows).toHaveLength(4)
    expect(m.text()).not.toContain('img')
    m.unmount()
  })

  test('test_no_caller_gives_empty_agents_cell', async () => {
    const m = await mountNow()
    const embed = m.all('.u-list[data-list="serving"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('embed'))
    expect(embed).toBeDefined()
    const cell = embed?.querySelector('[data-col="agents"]')
    expect(cell?.textContent).toBe('')
    m.unmount()
  })

  test('test_missing_sensor_shows_empty_cell_not_nan', async () => {
    const m = await mountNow()
    const npu = m.all('.u-list[data-list="hardware"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('NPU'))
    const cell = npu?.querySelector('[data-col="value"]')
    expect(cell?.textContent).toBe('')
    expect(m.text()).not.toContain('NaN')
    expect(m.text()).not.toContain('undefined')
    m.unmount()
  })

  test('test_plugin_card_is_not_on_now_and_degraded_events_tip_says_plain_text', () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    const card = mount(<PluginCard health={[{ agent: 'hal0', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'degraded' } }]} />)
    const tips = card.all('.u-list[data-list="plugin"] .u-mark').map((x) => x.getAttribute('data-tip') ?? '')
    expect(tips.some((t) => t.includes('plain text'))).toBe(true)
    card.unmount()
  })

  test('test_now_has_no_plugin_card', async () => {
    const m = await mountNow()
    expect(m.all('.u-list[data-list="plugin"]')).toHaveLength(0)
    m.unmount()
  })

  test('test_plugin_health_route_missing_shows_unavailable_card_only', () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    const m = mount(<PluginCard health={[]} missing />)
    expect(m.all('.u-banner-warn').length).toBe(1)
    expect(m.all('.u-list').length).toBe(0)
    m.unmount()
  })
})

describe('now row drawers', () => {
  test('test_serving_row_opens_a_drawer_with_the_slot_link', async () => {
    const m = await mountNow()
    const row = m.all('.u-list[data-list="serving"] .u-list-row:not(.u-list-head)')[0]
    await act(async () => {
      row.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const drawer = document.querySelector('.u-drawer')
    expect(drawer?.textContent).toContain('Speed')
    expect(drawer?.querySelector('a')?.getAttribute('href')).toContain('slots')
    m.unmount()
  })
  test('test_hardware_row_opens_a_drawer_with_what_the_reading_is', async () => {
    const m = await mountNow()
    const row = m.all('.u-list[data-list="hardware"] .u-list-row:not(.u-list-head)')[0]
    await act(async () => {
      row.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(document.querySelector('.u-drawer')?.textContent).toContain('What it is')
    m.unmount()
  })
})
