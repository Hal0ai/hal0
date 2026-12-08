// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { withParam } from '../params'
import { UsageTab } from '../UsageTab'
import { barWidth, chartSlots, usageRows } from '../usage'
import type { StatsUsage } from '../../../api/hooks/useStatsUsage'
import { stubEventSource, stubFetch } from './helpers'

const row = (key: string, out: number, req: number, err: number, ttft: number | null) => ({
  key, requests: req, errors: err, tokens_in: out / 2, tokens_out: out, tps_avg: 30, ttft_p50_ms: ttft,
})
const USAGE: StatsUsage = {
  window: '24h',
  from: '2026-12-07T09:00:00Z',
  to: '2026-12-08T09:00:00Z',
  bucket_s: 1800,
  buckets: [
    { ts: '2026-12-07T09:00:00Z', tokens: { agent: 40_000, code: 10_000 } },
    { ts: '2026-12-07T09:30:00Z', tokens: { agent: 20_000, fast: 5_000 } },
  ],
  totals: { requests: 840, errors: 12, tokens_in: 1_000_000, tokens_out: 1_500_000, tps_avg: 33, ttft_ms: { p50: 400, p95: 2600 }, queue_ms: { p50: 210, p95: 1130 } },
  by_slot: [row('code', 1_234_567, 238, 9, 610), row('agent', 412_000, 412, 3, 420), row('fast', 190_000, 190, 0, null)],
  by_model: [row('qwen3-8b', 1_836_567, 840, 12, 450)],
}

const ROUTES = {
  '/api/stats/usage': USAGE,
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

const mountUsage = async (params: Record<string, string>) => {
  restore.push(stubFetch(ROUTES))
  restore.push(stubEventSource().restore)
  const m = mount(<UsageTab route={{ area: 'activity', tab: 'usage', params }} />)
  await waitForDom(() => m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').length > 0, 'the usage rows')
  return m
}

describe('activity usage tab', () => {
  test('test_window_and_by_round_trip_through_the_route', async () => {
    const route = { area: 'activity' as const, tab: 'usage', params: { window: '1h', by: 'slot' } }
    expect(withParam(route, 'window', '30d').params).toEqual({ window: '30d', by: 'slot' })
    expect(withParam(route, 'by', 'model').params).toEqual({ window: '1h', by: 'model' })
    const m = await mountUsage({ window: '7d', by: 'model' })
    const pressed = m.all('.u-seg-opt').filter((b) => b.getAttribute('aria-pressed') === 'true').map((b) => b.textContent)
    expect(pressed).toEqual(['7d', 'By model'])
    m.unmount()
  })

  test('test_all_five_windows_are_offered', async () => {
    const m = await mountUsage({})
    expect(m.all('.u-seg-opt').map((b) => b.textContent).slice(0, 5)).toEqual(['1h', '24h', '7d', '30d', '90d'])
    m.unmount()
  })

  test('test_rows_most_tokens_first_and_chart_slots_by_tokens', () => {
    expect(usageRows(USAGE, 'slot').map((r) => r.key)).toEqual(['code', 'agent', 'fast'])
    expect(chartSlots(USAGE)).toEqual(['agent', 'code', 'fast'])
    expect(barWidth(1800)).toBe('30 min')
    expect(barWidth(10800)).toBe('3 h')
    expect(barWidth(86400)).toBe('1 d')
  })

  test('test_tiles_read_the_route_totals', async () => {
    const m = await mountUsage({})
    const text = m.all('.ac-kpi').map((k) => k.textContent ?? '')
    expect(text[0]).toContain('2.5M')
    expect(text[2]).toContain('1.4%')
    expect(text[4]).toContain('0.40')
    expect(text[5]).toContain('0.21')
    m.unmount()
  })

  test('test_null_latency_is_an_empty_cell', async () => {
    const m = await mountUsage({ by: 'slot' })
    const fast = m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('fast'))
    expect(fast?.querySelector('[data-col="ttft"]')?.textContent).toBe('')
    m.unmount()
  })

  test('test_large_numbers_use_count_format', async () => {
    const m = await mountUsage({ by: 'slot' })
    const code = m.all('.u-list[data-list="usage"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('code'))
    expect(code?.querySelector('[data-col="out"]')?.textContent).toBe('1.2M')
    m.unmount()
  })
})
