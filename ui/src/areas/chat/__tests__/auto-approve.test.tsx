// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { useAutoApprove } from '../useAutoApprove'

const ask = (id: string, state = 'pending') => ({ id, run_id: 'run-1', root_run_id: 'run-1', agent: 'a', summary: 's', tool: 't', created_at: '2026-12-09T10:00:00Z', state })
const posts: Array<{ url: string; body: string }> = []

let queue: unknown[] = []

function Probe({ on }: { on: boolean }) {
  useAutoApprove('run-1', on, 'hermes')
  return null
}

beforeEach(() => {
  posts.length = 0
  queue = []
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') posts.push({ url: String(url), body: String(init.body) })
      if (String(url).includes('/api/chat/sessions/run%3Arun-1')) return new Response(JSON.stringify({ session: { id: 'hermes:S1' }, turns: [] }), { status: 200, headers: { 'content-type': 'application/json' } })
      if (String(url).endsWith('/api/agent/approvals')) return new Response(JSON.stringify({ approvals: queue }), { status: 200, headers: { 'content-type': 'application/json' } })
      const body = init?.method === 'POST' ? {} : { approvals: [ask('a1'), ask('a2', 'approved')] }
      return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })
    }),
  )
})
afterEach(() => vi.unstubAllGlobals())
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

describe('auto-approve', () => {
  test('test_off_answers_nothing', async () => {
    const m = mount(<Probe on={false} />)
    await settle()
    expect(posts).toEqual([])
    m.unmount()
  })
  test('test_on_approves_each_pending_call_once', async () => {
    const m = mount(<Probe on />)
    await settle()
    await settle()
    expect(posts.map((p) => p.url)).toEqual(['/api/runs/approvals/a1'])
    expect(JSON.parse(posts[0].body)).toEqual({ choice: 'approve', auto: true })
    m.unmount()
  })
  test('test_on_approves_a_queued_hal0_call_of_this_chats_session_after_the_switch', async () => {
    const item = (id: string, session_id = 'S1', client_id = 'agent:hermes') => ({ id, tool: 'slot_restart', args: {}, client_id, session_id, state: 'pending' })
    queue = [item('old')]
    const m = mount(<Probe on />)
    await settle()
    queue = [item('old'), item('q1'), item('other', 'S2'), item('wrongagent', 'S1', 'agent:pi'), { ...item('none'), session_id: null }]
    // The list is read again after the poll interval.
    await act(async () => { await new Promise((r) => setTimeout(r, 2300)) })
    const urls = posts.map((p) => p.url)
    expect(urls).toContain('/api/agent/approvals/q1/approve')
    expect(urls).not.toContain('/api/agent/approvals/old/approve')
    expect(urls).not.toContain('/api/agent/approvals/other/approve')
    expect(urls).not.toContain('/api/agent/approvals/none/approve')
    // Right session but another agent, and right agent but another session, are both left alone.
    expect(urls).not.toContain('/api/agent/approvals/wrongagent/approve')
    expect(JSON.parse(posts.find((p) => p.url.includes('q1'))?.body ?? '{}')).toEqual({ choice: 'approve', auto: true })
    m.unmount()
  })
  test('test_off_leaves_a_queued_hal0_call_alone', async () => {
    queue = [{ id: 'q1', tool: 'slot_restart', args: {}, client_id: 'agent:hermes', session_id: 'S1', state: 'pending' }]
    const m = mount(<Probe on={false} />)
    await settle()
    await settle()
    expect(posts).toEqual([])
    m.unmount()
  })
})
