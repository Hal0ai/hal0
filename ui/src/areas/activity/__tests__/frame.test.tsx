// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { ActivityView } from '../ActivityView'
import { VerdictStrip } from '../VerdictStrip'
import { verdict } from '../verdict'
import { stubEventSource, stubFetch } from './helpers'

const route = (over: { tab?: string; params?: Record<string, string> } = {}) => ({
  area: 'activity' as const,
  params: {},
  ...over,
})

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const clickEl = async (el: Element | null) => {
  await act(async () => {
    el?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

describe('activity frame', () => {
  test('test_five_tabs_in_order', () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    const m = mount(<ActivityView route={route()} />)
    expect(m.all('.u-tab').map((t) => t.textContent)).toEqual(['Now', 'Runs', 'Usage', 'Events', 'Logs'])
    m.unmount()
  })

  test('test_verdict_empty_shows_all_clear_mark', () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    const problems = verdict({ slots: [], health: [], engine: { state: 'unknown' }, disk: { freeBytes: 0 } })
    expect(problems).toEqual([])
    const m = mount(<VerdictStrip problems={problems} summary={{ loaded: 0, total: 0, serving: 0, free: null }} />)
    expect(m.all('.u-mark-ok').length).toBe(1)
    m.unmount()
  })

  test('test_failed_slot_problem_links_to_its_log_and_slot', () => {
    const problems = verdict({
      slots: [{ name: 'fast', state: 'error' }],
      health: [],
      engine: { state: 'unknown' },
      disk: { freeBytes: 0 },
    })
    expect(problems).toHaveLength(1)
    expect(problems[0].slot).toBe('fast')
    expect(problems[0].href).toContain('logs')
    expect(problems[0].href).toContain('fast')
    const m = mount(<VerdictStrip problems={problems} summary={{ loaded: 0, total: 0, serving: 0, free: null }} />)
    expect(m.all('.ac-verdict-link').map((a) => a.getAttribute('href'))).toEqual([
      '#activity/logs?source=slot%3Afast',
      '#slots/slots/fast',
    ])
    m.unmount()
  })

  test('test_degraded_plugin_problem_names_the_piece', () => {
    const problems = verdict({
      slots: [],
      health: [{ agent: 'hal0', pieces: { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'degraded' } }],
      engine: { state: 'unknown' },
      disk: { freeBytes: 0 },
    })
    expect(problems).toHaveLength(1)
    expect(problems[0].tip).toContain('events')
    expect(problems[0].tip).toContain('plain text')
  })

  test('test_tools_not_listed_is_a_problem_and_listed_is_not', () => {
    const pieces = { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' } as const
    const base = { slots: [], engine: { state: 'unknown' }, disk: { freeBytes: 0 } }
    const late = verdict({ ...base, health: [{ agent: 'scout', pieces, granted_tools: 'not_listed' }] })
    expect(late).toHaveLength(1)
    expect(late[0].label).toBe('scout')
    expect(late[0].tip).toContain('operator tools')
    expect(verdict({ ...base, health: [{ agent: 'scout', pieces, granted_tools: 'listed' }] })).toHaveLength(0)
  })

  test('test_diagnostics_button_on_every_tab', () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    for (const tab of ['now', 'usage', 'events', 'logs', 'runs']) {
      const m = mount(<ActivityView route={route({ tab })} />)
      expect(m.all('.u-btn').length, `no diagnostics button on ${tab}`).toBeGreaterThan(0)
      m.unmount()
    }
  })

  test('test_diagnostics_offers_the_download_and_the_command', async () => {
    restore.push(stubFetch({}))
    restore.push(stubEventSource().restore)
    const m = mount(<ActivityView route={route()} />)
    await m.click('.u-btn')
    const modal = document.querySelector('.u-modal')
    expect(modal?.querySelector('code')?.textContent).toBe('hal0 doctor bundle')
    expect(modal?.querySelector('[role="switch"]')?.getAttribute('aria-checked')).toBe('false')
    expect(modal?.textContent).toContain('Download')
    m.unmount()
  })
})

describe('verdict: failing more often and running hot', () => {
  const base = { slots: [], health: [], engine: { state: 'unknown' }, disk: { freeBytes: 0 } }
  test('test_slot_failing_more_often_than_its_week', () => {
    const out = verdict({ ...base, errors: [{ slot: 'code', hourRequests: 100, hourErrors: 5, weekRequests: 1000, weekErrors: 7 }] })
    expect(out.map((p) => p.label)).toEqual(['code'])
  })
  test('test_steady_error_rate_or_thin_data_is_quiet', () => {
    const out = verdict({
      ...base,
      errors: [
        { slot: 'a', hourRequests: 100, hourErrors: 5, weekRequests: 1000, weekErrors: 50 },
        { slot: 'b', hourRequests: 5, hourErrors: 5, weekRequests: 5, weekErrors: 0 },
      ],
    })
    expect(out).toEqual([])
  })
  test('test_hot_box_is_a_problem', () => {
    expect(verdict({ ...base, tempC: 84 }).map((p) => p.label)).toEqual(['Temperature'])
    expect(verdict({ ...base, tempC: 61 })).toEqual([])
  })
})
