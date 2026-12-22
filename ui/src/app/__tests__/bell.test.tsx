// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { waitForDom } from '../../test/settle-queries'
import { Bell } from '../Bell'
import { COPY } from '../copy'

let approvals: unknown[] = []
let posts: string[] = []
let approvalsDown = false
let slots: unknown[] = []
let pulls: unknown[] = []

class FakeStream {
  static last: FakeStream | null = null
  onmessage: ((e: MessageEvent<string>) => void) | null = null
  onerror: (() => void) | null = null
  constructor(public url: string) {
    FakeStream.last = this
  }
  say(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent<string>)
  }
  close() {}
}

beforeEach(() => {
  localStorage.clear()
  FakeStream.last = null
  vi.stubGlobal('EventSource', FakeStream)
  approvals = []
  posts = []
  approvalsDown = false
  slots = []
  pulls = []
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(String(url))
        approvals = []
        return new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (String(url).endsWith('/api/agent/approvals')) {
        if (approvalsDown) return new Response('{}', { status: 500 })
        return new Response(JSON.stringify({ approvals }), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (String(url).endsWith('/api/slots')) return new Response(JSON.stringify(slots), { status: 200, headers: { 'content-type': 'application/json' } })
      if (String(url).endsWith('/api/models/pulls')) return new Response(JSON.stringify(pulls), { status: 200, headers: { 'content-type': 'application/json' } })
      return new Response('[]', { status: 200, headers: { 'content-type': 'application/json' } })
    }),
  )
})

afterEach(() => vi.unstubAllGlobals())

const queued = { id: 'ap1', tool: 'slot_delete', args: {} }

describe('bell', () => {
  test('test_quiet_bell_says_nothing_needs_you', async () => {
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') === null && approvals.length === 0, 'quiet')
    await m.click('.app-bell-btn')
    await waitForDom(() => m.text().includes(String(COPY.text.bellEmpty)), 'empty line')
    m.unmount()
  })
  test('test_queued_approval_shows_count_and_both_actions', async () => {
    approvals = [queued]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]')?.textContent === '1', 'count')
    await m.click('.app-bell-btn')
    const labels = m.all('.app-bell-row button').map((b) => b.textContent)
    expect(labels).toEqual([COPY.action.review, COPY.action.approve, COPY.action.deny])
    expect(m.text()).toContain('slot_delete')
    m.unmount()
  })
  test('test_approve_posts_and_the_row_leaves', async () => {
    approvals = [queued]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    await m.click('.app-bell-row button:nth-of-type(2)')
    await waitForDom(() => posts.length === 1 && m.container.querySelector('.app-bell-row') === null, 'row gone')
    expect(posts).toEqual(['/api/agent/approvals/ap1/approve'])
    m.unmount()
  })
  test('test_deny_posts_deny', async () => {
    approvals = [queued]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    await m.click('.app-bell-row button:nth-of-type(3)')
    await waitForDom(() => posts.length === 1, 'post')
    expect(posts).toEqual(['/api/agent/approvals/ap1/deny'])
    m.unmount()
  })
  test('test_a_failed_read_does_not_claim_all_clear', async () => {
    approvalsDown = true
    const m = mount(<Bell />)
    await m.click('.app-bell-btn')
    await waitForDom(() => m.text().includes(String(COPY.text.bellUnavailable)), 'unavailable line')
    expect(m.text()).not.toContain('Nothing needs you')
    m.unmount()
  })
  test('test_approval_line_names_agent_tool_arg_and_wait', async () => {
    approvals = [{ id: 'ap2', tool: 'terminal', client_id: 'scout', args: { cwd: '/w' }, enqueued_at: Date.now() / 1000 - 125 }]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    expect(m.container.querySelector('.app-bell-text')?.textContent).toBe('scout wants terminal · /w. Waiting 2 min.')
    m.unmount()
  })
  test('test_failed_slot_offers_restart_and_view_slot', async () => {
    // `error` is what the server sends for a slot that failed to load (src/hal0/slots/state.py:95).
    slots = [{ name: 'main', state: 'error' }]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    expect(m.all('.app-bell-row[data-kind=slot] button').map((b) => b.textContent)).toEqual([COPY.action.restart, COPY.action.viewSlot])
    m.unmount()
  })
  test('test_failed_download_offers_retry_and_clear_by_model', async () => {
    pulls = [{ job_id: 'j1', model_id: 'm1', hf_repo: 'org/m1', state: 'failed' }]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    expect(m.all('.app-bell-row[data-kind=pull] button').map((b) => b.textContent)).toEqual([COPY.action.retry, COPY.action.clear])
    await m.click('.app-bell-row[data-kind=pull] button')
    await waitForDom(() => posts.includes('/api/models/m1/pull'), 'retry post')
    m.unmount()
  })
  test('test_the_row_names_the_agent_not_its_client_id', async () => {
    approvals = [{ ...queued, client_id: 'agent:hermes' }]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    expect(m.text()).toContain('hermes wants slot_delete')
    expect(m.text()).not.toContain('agent:')
    m.unmount()
  })
  test('test_a_call_that_failed_after_approval_comes_from_the_stream_and_stays_until_cleared', async () => {
    const m = mount(<Bell />)
    const es = FakeStream.last
    expect(es?.url).toBe('/api/agent/approvals/events')
    const failed = { id: 'f1', tool: 'slot_restart', client_id: 'agent:hermes', state: 'failed', error: 'slot.not_found', withdrawn: false }
    act(() => {
      es?.say({ kind: 'snapshot', entry: { ...failed, id: 'w1', withdrawn: true } })
      es?.say({ kind: 'executed', entry: { ...failed, id: 'ok1', state: 'executed' } })
      es?.say({ kind: 'failed', entry: failed })
    })
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]')?.textContent === '1', 'one failed row')
    await m.click('.app-bell-btn')
    expect(m.text()).toContain('hermes\'s slot_restart failed after you approved it: slot.not_found')
    await m.click('.app-bell-row button')
    await waitForDom(() => m.container.querySelector('.app-bell-row') === null, 'cleared')
    m.unmount()
    // A new page (a reload) is told of the same failure again, and it stays cleared.
    const again = mount(<Bell />)
    act(() => FakeStream.last?.say({ kind: 'snapshot', entry: failed }))
    await waitForDom(() => again.container.querySelector('[data-testid=bell-count]') === null && approvals.length === 0, 'still clear')
    again.unmount()
  })
})
