// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { waitForDom } from '../../test/settle-queries'
import { Bell } from '../Bell'
import { COPY } from '../copy'

let approvals: unknown[] = []
let posts: string[] = []
let approvalsDown = false

beforeEach(() => {
  approvals = []
  posts = []
  approvalsDown = false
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
    expect(labels).toEqual([COPY.action.approve, COPY.action.deny])
    expect(m.text()).toContain('slot_delete')
    m.unmount()
  })
  test('test_approve_posts_and_the_row_leaves', async () => {
    approvals = [queued]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    await m.click('.app-bell-row button')
    await waitForDom(() => posts.length === 1 && m.container.querySelector('.app-bell-row') === null, 'row gone')
    expect(posts).toEqual(['/api/agent/approvals/ap1/approve'])
    m.unmount()
  })
  test('test_deny_posts_deny', async () => {
    approvals = [queued]
    const m = mount(<Bell />)
    await waitForDom(() => m.container.querySelector('[data-testid=bell-count]') !== null, 'count')
    await m.click('.app-bell-btn')
    await m.click('.app-bell-row button:nth-of-type(2)')
    await waitForDom(() => posts.length === 1, 'post')
    expect(posts).toEqual(['/api/agent/approvals/ap1/deny'])
    m.unmount()
  })
  test('test_a_failed_read_does_not_claim_all_clear', async () => {
    approvalsDown = true
    const m = mount(<Bell />)
    await m.click('.app-bell-btn')
    await waitForDom(() => m.container.querySelector('.app-bell-row') !== null || m.text().length > 0, 'panel')
    expect(m.text()).not.toContain('Nothing needs you')
    m.unmount()
  })
})
