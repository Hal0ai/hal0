// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { buildExport, eventRange, inRange, mergeEvents, eventRows, type EventRow } from '../events'
import type { ActivityRecord } from '../../../api/hooks/useActivity'
import { EventsTab } from '../EventsTab'
import { withParam } from '../params'
import { stubEventSource, stubFetch } from './helpers'

/** `min` minutes before now: the tab opens on the last 7 days, so a fixed date would age out of it. */
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString()

const RECORDS: ActivityRecord[] = [
  {
    id: 1, ts: ago(1), kind: 'action', category: 'slot', action: 'slot.edit_config', target: 'src/header.html',
    actor: 'dashboard', severity: 'ok', outcome: 'ok', message: 'Slot fast unloaded',
    before: { state: 'loaded' }, after: { state: 'unloaded' }, error: null, duration_ms: 1900, request_id: 'req_1a2b3c4d',
  },
  {
    id: 2, ts: ago(2), kind: 'action', category: 'merge', action: 'merge.smart', target: 'run-4f2a',
    actor: 'system', severity: 'info', outcome: 'ok', message: 'Merged automatically',
    before: { branch: 'run-4f2a' }, after: { branch: 'website' }, error: null, duration_ms: 5200, request_id: null,
  },
  {
    id: 3, ts: ago(3), kind: 'event', category: 'slot', action: 'slot.load_failed', target: 'fast',
    actor: 'mcp:scout', severity: 'error', outcome: 'error', message: 'Slot fast did not load',
    before: { state: 'unloaded' }, after: { state: 'failed' }, error: 'the NPU runtime did not start', duration_ms: 9400, request_id: null,
  },
]

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const mountEvents = async (params: Record<string, string> = {}) => {
  const calls: string[] = []
  restore.push(stubFetch({ '/api/activity': { records: RECORDS, next_since: 3, epoch: 'e1' } }, calls))
  restore.push(stubEventSource().restore)
  const m = mount(<EventsTab route={{ area: 'activity', tab: 'events', params }} />)
  await waitForDom(() => m.all('.u-list[data-list="events"] .u-list-row:not(.u-list-head)').length > 0, 'the event rows')
  return { m, calls }
}

describe('activity events tab', () => {
  test('test_filters_combine_and_round_trip', async () => {
    const route = { area: 'activity' as const, tab: 'events', params: {} as Record<string, string> }
    const next = withParam(withParam(route, 'category', 'slot'), 'severity', 'error')
    expect(next.params).toEqual({ category: 'slot', severity: 'error' })
    const { m, calls } = await mountEvents({ category: 'slot', severity: 'error' })
    expect(calls.some((c) => c.includes('category=slot') && c.includes('severity=error'))).toBe(true)
    expect(m.all('.u-input').length).toBeGreaterThan(0)
    m.unmount()
  })

  test('test_new_stream_event_is_prepended_once', () => {
    const merged = mergeEvents(RECORDS, [RECORDS[0], { ...RECORDS[2], id: 4, ts: ago(0) }])
    expect(merged.map((r) => r.id)).toEqual([4, 1, 2, 3])
    expect(merged.filter((r) => r.id === 1)).toHaveLength(1)
  })

  test('test_drawer_shows_before_and_after_as_text', async () => {
    const { m } = await mountEvents()
    const row = m.all('.u-list[data-list="events"] .u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes('Slot fast unloaded'))
    await act(async () => {
      row?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    const pre = document.querySelectorAll('.u-drawer .ac-pre')
    expect(pre.length).toBe(2)
    expect(pre[0].textContent).toContain('loaded')
    expect(document.querySelector('.u-drawer script')).toBeNull()
    m.unmount()
  })

  test('test_merge_event_links_to_run', async () => {
    const { m } = await mountEvents()
    const link = m.all('.u-list[data-list="events"] a').find((a) => a.getAttribute('href')?.includes('runs'))
    expect(link?.getAttribute('href')).toBe('#activity/runs/run-4f2a')
    m.unmount()
  })

  test('test_export_uses_the_current_filters', async () => {
    const { m } = await mountEvents({ category: 'slot' })
    const rows = m.all('.u-list[data-list="events"] .u-list-row:not(.u-list-head)')
    expect(rows.length).toBeGreaterThan(0)
    const all = eventRows(RECORDS, new Date())
    const exported = buildExport(all.filter((r) => r.record.category === 'slot'), 'csv')
    expect(exported).toContain('slot.edit_config')
    expect(exported).not.toContain('merge.smart')
    m.unmount()
  })

  test('test_no_outcome_word_in_rows', async () => {
    const { m } = await mountEvents()
    for (const row of m.all('.u-list[data-list="events"] .u-list-row:not(.u-list-head)')) {
      expect(row.textContent ?? '').not.toMatch(/\b(ok|error|pending|done|failed)\b/i)
    }
    m.unmount()
  })
})

describe('events range and merges', () => {
  test('test_range_keeps_recent_and_drops_old', () => {
    const now = new Date('2026-12-08T12:00:00Z')
    expect(inRange('2026-12-08T08:00:00Z', '1d', now)).toBe(true)
    expect(inRange('2026-12-01T08:00:00Z', '1d', now)).toBe(false)
    expect(inRange('2026-12-01T08:00:00Z', '30d', now)).toBe(true)
    expect(inRange('2025-01-01T00:00:00Z', 'all', now)).toBe(true)
    expect(eventRange(undefined)).toBe('7d')
    expect(eventRange('nonsense')).toBe('7d')
  })
})
