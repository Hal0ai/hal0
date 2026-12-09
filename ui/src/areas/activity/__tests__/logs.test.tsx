// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { buildLogExport, createLogBuffer, lineInRange, logRange, type LogLine } from '../log-buffer'
import { LogsTab } from '../LogsTab'
import { stubEventSource, stubFetch, waitFor } from './helpers'

// Relative to now: a fixed date ages out of the 24h range the tab asks for.
const ago = (sec: number) => new Date(Date.now() - sec * 1000).toISOString()

const ENTRIES = {
  entries: [
    { id: 1, ts: ago(50), source: 'hal0', level: 'info', msg: 'Slot fast unloaded after the idle timeout' },
    { id: 2, ts: ago(60), source: 'slot:code', level: 'warn', msg: 'The NPU runtime did not start, exit 1' },
    { id: 3, ts: ago(80), source: 'hal0', level: 'error', msg: 'Request cancelled by the caller' },
  ],
  next_since: 3,
}

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const mountLogs = async (params: Record<string, string> = {}) => {
  restore.push(
    stubFetch({
      '/api/journal': ENTRIES,
      '/api/slots': [{ name: 'fast', type: 'llm', device: 'vulkan', model: 'qwen3-8b', state: 'ready', metrics: {} }],
    }),
  )
  const streams = stubEventSource()
  restore.push(streams.restore)
  const m = mount(<LogsTab route={{ area: 'activity', tab: 'logs', params: { range: '24h', ...params } }} />)
  await waitForDom(() => m.all('.ac-log-line').length > 0, 'the log lines')
  return { m, streams }
}

describe('activity logs tab', () => {
  test('test_buffer_caps_at_max_and_drops_oldest', () => {
    const buffer = createLogBuffer(3)
    const line = (n: number): LogLine => ({ ts: `t${n}`, level: 'info', source: 'hal0', text: `line ${n}` })
    buffer.push([line(1), line(2), line(3), line(4)])
    expect(buffer.size()).toBe(3)
    expect(buffer.view({}).map((l) => l.text)).toEqual(['line 2', 'line 3', 'line 4'])
  })

  test('test_a_line_from_history_and_the_stream_tail_shows_once', () => {
    const buffer = createLogBuffer(10)
    const a: LogLine = { ts: '2026-12-09T10:00:00Z', level: 'info', source: 'hal0', text: 'started' }
    const b: LogLine = { ts: '2026-12-09T10:00:01Z', level: 'warn', source: 'hal0', text: 'slow' }
    buffer.push([a, b]) // history
    buffer.push([{ ...a }, { ...b }, { ts: '2026-12-09T10:00:02Z', level: 'info', source: 'hal0', text: 'new' }]) // stream replays the tail
    expect(buffer.view({}).map((l) => l.text)).toEqual(['started', 'slow', 'new'])
  })

  test('test_filter_by_level_and_text', () => {
    const buffer = createLogBuffer(10)
    buffer.push([
      { ts: 't1', level: 'info', source: 'hal0', text: 'the runtime did not start' },
      { ts: 't2', level: 'error', source: 'hal0', text: 'the runtime did not start' },
    ])
    expect(buffer.view({ level: 'error' })).toHaveLength(1)
    expect(buffer.view({ q: 'RUNTIME' })).toHaveLength(2)
    expect(buffer.view({ q: 'runtime' })).toHaveLength(2)
    expect(buffer.view({ q: 'nothing' })).toHaveLength(0)
  })

  test('test_follow_stops_when_the_user_scrolls_up_and_resumes_on_click', async () => {
    const { m } = await mountLogs()
    const follow = () => m.all('.ac-logbar .u-btn')[0]
    expect(follow().textContent).toBe('Pause')
    const pane = m.q('.ac-log')
    Object.defineProperty(pane, 'scrollHeight', { value: 1000, configurable: true, writable: true })
    Object.defineProperty(pane, 'clientHeight', { value: 200, configurable: true, writable: true })
    pane.scrollTop = 0
    await act(async () => {
      pane.dispatchEvent(new Event('scroll', { bubbles: true }))
    })
    expect(follow().textContent).toBe('Follow')
    await act(async () => {
      follow().dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    expect(follow().textContent).toBe('Pause')
    m.unmount()
  })

  test('test_log_text_with_markup_or_ansi_renders_as_text', async () => {
    restore.push(
      stubFetch({
        '/api/journal': {
          entries: [{ id: 9, ts: ago(50), source: 'hal0', level: 'info', msg: '<script>alert(1)</script> [31mred[0m' }],
          next_since: 1,
        },
      }),
    )
    restore.push(stubEventSource().restore)
    const m = mount(<LogsTab route={{ area: 'activity', tab: 'logs', params: { range: '24h' } }} />)
    await waitForDom(() => m.all('.ac-log-line').length > 0, 'the log line')
    expect(m.text()).toContain('<script>alert(1)</script>')
    expect(m.all('script').length).toBe(0)
    m.unmount()
  })

  test('test_download_contains_the_filtered_lines', () => {
    const lines: LogLine[] = [
      { ts: 't1', level: 'info', source: 'hal0', text: 'keep me' },
      { ts: 't2', level: 'error', source: 'hal0', text: 'drop me' },
    ]
    const exported = buildLogExport(lines.filter((l) => l.level === 'info'))
    expect(exported).toContain('keep me')
    expect(exported).not.toContain('drop me')
  })

  test('test_source_from_route_opens_that_slot_log', async () => {
    const { m, streams } = await mountLogs({ source: 'slot:fast' })
    await waitFor(() => streams.instances.length > 0, 2000)
    const slotStream = streams.instances.find((s) => s.url.includes('slots/fast'))
    expect(slotStream).toBeDefined()
    await act(async () => {
      slotStream?.emit('loading the model file')
    })
    await waitForDom(() => m.text().includes('loading the model file'), 'the slot log line')
    expect((m.q('select.u-input') as HTMLSelectElement).value).toBe('slot:fast')
    m.unmount()
  })
})

describe('log range', () => {
  test('test_range_default_and_cut', () => {
    const now = new Date('2026-12-08T12:00:00Z')
    expect(logRange(undefined)).toBe('1h')
    expect(lineInRange('2026-12-08T11:30:00Z', '1h', now)).toBe(true)
    expect(lineInRange('2026-12-08T09:00:00Z', '1h', now)).toBe(false)
    expect(lineInRange('2026-12-08T09:00:00Z', '6h', now)).toBe(true)
    expect(lineInRange('not a time', '5m', now)).toBe(true)
  })
})
