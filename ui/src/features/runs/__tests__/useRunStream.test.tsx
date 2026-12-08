// @vitest-environment happy-dom
import { act } from 'react'
import { beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { useRunStream } from '../useRunStream'
import { reduceRich } from '../events'
import { useStopRun } from '../../../api/v2/runs'
import type { RunStream } from '../../../api/v2/types'

vi.mock('../events', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../events')>()
  return { ...actual, reduceRich: vi.fn(actual.reduceRich) }
})

class FakeEventSource {
  static last: FakeEventSource | null = null
  private listeners = new Map<string, ((e: MessageEvent) => void)[]>()
  onerror: ((e: Event) => void) | null = null
  closed = false
  constructor(public url: string) {
    FakeEventSource.last = this
  }
  addEventListener(type: string, fn: (e: MessageEvent) => void) {
    const list = this.listeners.get(type) ?? []
    list.push(fn)
    this.listeners.set(type, list)
  }
  removeEventListener(type: string, fn: (e: MessageEvent) => void) {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter((f) => f !== fn))
  }
  close() {
    this.closed = true
  }
  emit(type: string, data: unknown) {
    const ev = new MessageEvent(type, { data: typeof data === 'string' ? data : JSON.stringify(data) })
    for (const fn of this.listeners.get(type) ?? []) fn(ev)
  }
  fail() {
    this.onerror?.(new Event('error'))
  }
}

const source = (): FakeEventSource => {
  if (!FakeEventSource.last) throw new Error('no event source was opened')
  return FakeEventSource.last
}

function Probe({ runId, latest }: { runId: string | null; latest: { current: RunStream | null } }) {
  const stream = useRunStream(runId)
  latest.current = stream
  return null
}

function StopProbe({ id, expose }: { id: string; expose: { current: (() => Promise<void>) | null } }) {
  const { stop } = useStopRun(id)
  expose.current = stop
  return null
}

const delta = (seq: number, text: string) => ({ seq, type: 'text.delta', run_id: 'run-1', text })

describe('useRunStream', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource)
    FakeEventSource.last = null
    vi.mocked(reduceRich).mockClear()
  })

  test('test_three_rejected_events_switch_to_plain', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    await act(async () => {
      source().emit('text.delta', { seq: 1, type: 'text.delta', run_id: 'run-1' })
      source().emit('text.delta', { seq: 2, type: 'text.delta', run_id: 'run-1' })
    })
    expect(latest.current?.mode).toBe('rich')
    await act(async () => {
      source().emit('text.delta', { seq: 3, type: 'text.delta', run_id: 'run-1' })
    })
    expect(latest.current?.mode).toBe('plain')
    m.unmount()
  })

  test('test_malformed_event_is_skipped_and_text_kept', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    await act(async () => {
      source().emit('text.delta', delta(1, 'kept'))
    })
    await act(async () => {
      source().emit('text.delta', { seq: 2, type: 'text.delta', run_id: 'run-1' })
    })
    expect(latest.current?.text).toBe('kept')
    expect(latest.current?.mode).toBe('rich')
    m.unmount()
  })

  test('test_reduce_rich_throw_switches_to_plain_and_text_continues', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    vi.mocked(reduceRich).mockImplementationOnce(() => {
      throw new Error('rich view broke')
    })
    await act(async () => {
      source().emit('text.delta', delta(1, 'still readable'))
    })
    expect(latest.current?.mode).toBe('plain')
    expect(latest.current?.text).toBe('still readable')
    m.unmount()
  })

  test('test_stream_opened_after_the_run_ended_replays_to_the_full_answer', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    const run = { id: 'run-1', parent_id: null, root_id: 'run-1', agent: 'hermes', project: null, slot: 'agent', task: 'hi', writes: false, state: 'done', started_at: null, ended_at: null }
    await act(async () => {
      source().emit('text.delta', delta(0, 'Hi there'))
      source().emit('run.completed', { seq: 1, type: 'run.completed', run_id: 'run-1', output: 'Hi there' })
      source().emit('run.state', { seq: 2, type: 'run.state', run_id: 'run-1', run })
    })
    expect(latest.current?.text).toBe('Hi there')
    expect(latest.current?.status).toBe('done')
    // The server closes the connection after the last event: that is not a failure.
    await act(async () => {
      source().fail()
    })
    expect(latest.current?.status).toBe('done')
    expect(latest.current?.mode).toBe('rich')
    expect(latest.current?.text).toBe('Hi there')
    expect(source().closed).toBe(true)
    m.unmount()
  })

  test('test_stream_error_falls_back_to_final_output', async () => {
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        calls.push(String(url))
        return new Response(JSON.stringify({ output: 'the final output' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    await act(async () => {
      source().emit('text.delta', delta(1, 'half '))
      source().emit('text.delta', delta(2, 'a sentence'))
    })
    expect(latest.current?.text).toBe('half a sentence')
    await act(async () => {
      source().fail()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(latest.current?.mode).toBe('plain')
    expect(latest.current?.text).toBe('the final output')
    expect(calls.filter((c) => c.includes('/api/runs/run-1'))).toHaveLength(1)
    m.unmount()
  })

  test('test_rich_false_run_is_plain_from_the_start', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    await act(async () => {
      source().emit('run.state', {
        seq: 1,
        type: 'run.state',
        run_id: 'run-1',
        run: { id: 'run-1', rich: false, state: 'running' },
      })
    })
    expect(latest.current?.mode).toBe('plain')
    m.unmount()
  })

  test('test_mode_never_returns_to_rich_within_a_turn', async () => {
    const latest = { current: null as RunStream | null }
    const m = mount(<Probe runId="run-1" latest={latest} />)
    await act(async () => {
      source().emit('text.delta', { seq: 1, type: 'text.delta', run_id: 'run-1' })
      source().emit('text.delta', { seq: 2, type: 'text.delta', run_id: 'run-1' })
      source().emit('text.delta', { seq: 3, type: 'text.delta', run_id: 'run-1' })
    })
    expect(latest.current?.mode).toBe('plain')
    await act(async () => {
      source().emit('text.delta', delta(4, 'more'))
    })
    expect(latest.current?.mode).toBe('plain')
    expect(latest.current?.text).toBe('more')
    m.unmount()
  })

  test('test_stop_called_twice_sends_one_request', async () => {
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        calls.push(String(url))
        return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }),
    )
    const expose = { current: null as (() => Promise<void>) | null }
    const m = mount(<StopProbe id="run-1" expose={expose} />)
    await act(async () => {
      await Promise.all([expose.current?.(), expose.current?.()])
    })
    expect(calls.filter((c) => c.includes('/stop'))).toHaveLength(1)
    m.unmount()
  })
})
