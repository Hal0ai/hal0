// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { withParam } from '../params'
import { UsageTab } from '../UsageTab'
import { statsToUsage, usageRows } from '../usage'
import type { SlotActivity } from '../../../api/hooks/useSlotActivity'
import type { StatsSummary } from '../../../api/hooks/useStatsSummary'
import { stubEventSource, stubFetch } from './helpers'

const SUMMARY: StatsSummary = {
  window: { from: '2026-12-08T08:00:00Z', to: '2026-12-08T09:00:00Z', bucket: '1h' },
  totals: { requests: 846, ok: 830, errors: 16, tokens_completed: 1_284_512 },
  by_model: [
    { model_id: 'qwen3-8b', runner: 'llama-server', device: 'vulkan', modality: 'text', ttft_ms: { p50: 420, p95: 1900 }, tps_decode: { avg: 31, p50: 30 }, tps_prefill: { avg: 640 }, spec_accept_rate: 0.1, ok: 620, errors: 12 },
    { model_id: 'embed-large-v2', runner: 'llama-server', device: 'vulkan', modality: 'embedding', ttft_ms: { p50: 90, p95: null }, tps_decode: { avg: 410, p50: 402 }, tps_prefill: { avg: 900 }, spec_accept_rate: null, ok: 210, errors: 4 },
  ],
  buckets: [{ ts: '2026-12-08T09:00:00Z', requests: 30, tokens_completed: 40_000 }],
}

const SLOT_ACTIVITY: SlotActivity = {
  window: '1h',
  window_s: 3600,
  bucket_s: 60,
  buckets: 60,
  end: '2026-12-08T09:00:00Z',
  fleet: { gpu_util: [], npu_util: [] },
  slots: {
    agent: { tps: [], peak_tps: 41, tokens: 412_000, requests: 412, errors: 3, ttft_p50_ms: 420 },
    code: { tps: [], peak_tps: 31, tokens: 1_234_567, requests: 238, errors: 9, ttft_p50_ms: 610 },
    fast: { tps: [], peak_tps: 92, tokens: 190_000, requests: 190, errors: 1, ttft_p50_ms: null },
  },
}

const ROUTES = {
  '/api/stats': SUMMARY,
  '/api/stats/activity': SLOT_ACTIVITY,
  '/api/slots': [
    { name: 'agent', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'ready', metrics: {} },
    { name: 'code', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'ready', metrics: {} },
    { name: 'fast', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'ready', metrics: {} },
  ],
}

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const mountUsage = async (params: Record<string, string>, waitForRows = true) => {
  restore.push(stubFetch(ROUTES))
  restore.push(stubEventSource().restore)
  const m = mount(<UsageTab route={{ area: 'activity', tab: 'usage', params }} />)
  if (waitForRows) await waitForDom(() => m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').length > 0, 'the usage rows')
  else await waitForDom(() => m.all('.u-banner-warn').length > 0, 'the unavailable banner')
  return m
}

describe('activity usage tab', () => {
  test('test_window_and_by_round_trip_through_the_route', async () => {
    const route = { area: 'activity' as const, tab: 'usage', params: { window: '1h', by: 'slot' } }
    expect(withParam(route, 'window', '24h').params).toEqual({ window: '24h', by: 'slot' })
    expect(withParam(route, 'by', 'model').params).toEqual({ window: '1h', by: 'model' })
    expect(withParam(route, 'by', null).params).toEqual({ window: '1h' })
    const m = await mountUsage({ window: '24h', by: 'model' })
    const pressed = m.all('.u-seg-opt').filter((b) => b.getAttribute('aria-pressed') === 'true').map((b) => b.textContent)
    expect(pressed).toEqual(['24h', 'Model'])
    m.unmount()
  })

  test('test_rows_sorted_by_tokens_descending', () => {
    const stats = statsToUsage(SUMMARY, SLOT_ACTIVITY)
    const rows = usageRows(stats, 'slot')
    expect(rows.map((r) => r.key)).toEqual(['code', 'agent', 'fast'])
    expect(rows[0].tokens).toBe(1_234_567)
  })

  test('test_by_agent_unavailable_when_backend_has_no_caller_field', async () => {
    const m = await mountUsage({ by: 'agent' }, false)
    expect(m.all('.u-banner-warn').length).toBe(1)
    expect(m.all('.u-list[data-list="usage"]').length).toBe(0)
    m.unmount()
    const slot = await mountUsage({ by: 'slot' })
    expect(slot.all('.u-banner-warn').length).toBe(0)
    expect(slot.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').length).toBe(3)
    slot.unmount()
  })

  test('test_null_latency_is_an_empty_cell', async () => {
    const m = await mountUsage({ by: 'slot' })
    const fast = m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('fast'))
    expect(fast?.querySelector('[data-col="p50"]')?.textContent).toBe('')
    m.unmount()
  })

  test('test_large_numbers_use_count_format', async () => {
    const m = await mountUsage({ by: 'slot' })
    const code = m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('code'))
    expect(code?.querySelector('[data-col="tokens"]')?.textContent).toBe('1.2M')
    m.unmount()
  })
})
