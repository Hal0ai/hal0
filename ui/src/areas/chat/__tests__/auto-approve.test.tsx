// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { useAutoApprove } from '../useAutoApprove'

const ask = (id: string, state = 'pending') => ({ id, run_id: 'run-1', root_run_id: 'run-1', agent: 'a', summary: 's', tool: 't', created_at: '2026-12-09T10:00:00Z', state })
const posts: Array<{ url: string; body: string }> = []

function Probe({ on }: { on: boolean }) {
  useAutoApprove('run-1', on)
  return null
}

beforeEach(() => {
  posts.length = 0
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') posts.push({ url: String(url), body: String(init.body) })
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
})
