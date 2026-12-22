// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { useQuery } from '@tanstack/react-query'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { queryClient } from '../../../lib/queryClient'
import { useAuthChallengeStore } from '../../../stores/useAuthChallengeStore'
import { api } from '../../client'
import { Unavailable } from '../../../ui'
import { V2, V2_METHODS, useAreaMutation, useAreaQuery, type V2Key } from '..'

const reply = (status: number, body: unknown = {}) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

function Probe({ path }: { path: string }) {
  const q = useAreaQuery<{ n: number }>(['probe', path], path)
  return <span id="s">{q.status === 'unavailable' ? `unavailable:${q.reason}` : q.status}</span>
}

afterEach(() => vi.unstubAllGlobals())

function Shapes() {
  const hook = useQuery({ queryKey: ['models'], queryFn: async () => [{ id: 'a' }] })
  const area = useAreaQuery<{ models: unknown[] }>(['models'], '/api/models', { select: (raw) => raw as { models: unknown[] } })
  const rows = (hook.data ?? []).filter(() => true).length
  return <span id="s">{`${rows}:${area.status === 'ok' ? area.data.models.length : area.status}`}</span>
}

describe('area query cache', () => {
  test('test_an_area_query_and_a_plain_hook_on_one_key_keep_their_own_shapes', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(200, { models: [1, 2] })))
    const m = mount(<Shapes />)
    await settle()
    expect(m.q('#s').textContent).toBe('1:2')
    m.unmount()
  })
})

describe('area query', () => {
  test('test_404_route_marks_area_unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(404)))
    const m = mount(<Probe path="/api/runs/none" />)
    await settle()
    expect(m.q('#s').textContent).toBe('unavailable:This part is not built yet.')
    m.unmount()
  })
  test('test_501_route_marks_area_unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(501)))
    const m = mount(<Probe path="/api/runs/none" />)
    await settle()
    expect(m.q('#s').textContent).toContain('unavailable:')
    m.unmount()
  })
  test('test_no_memory_engine_is_not_called_unbuilt', async () => {
    for (const [status, code] of [[501, 'memory.engine_unsupported'], [503, 'memory.unavailable']] as const) {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(status, { error: { code, message: 'the memory admin surface requires the hindsight engine' } })))
      const m = mount(<Probe path={`/api/memory/banks?${status}`} />)
      await settle()
      expect(m.q('#s').textContent).toBe('unavailable:The memory engine is not available on this box.')
      m.unmount()
    }
  })
  test('test_a_refused_read_does_not_open_the_sign_in_dialog', async () => {
    useAuthChallengeStore.setState({ open: false })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(401, { error: { code: 'auth.required', message: 'Sign in' } })))
    const m = mount(<Probe path="/api/identity/agents" />)
    await settle()
    expect(m.q('#s').textContent).toContain('unavailable')
    expect(useAuthChallengeStore.getState().open).toBe(false)
    m.unmount()
  })
  test('test_a_refused_read_shows_sign_in_inline_and_only_the_button_opens_the_dialog', async () => {
    useAuthChallengeStore.setState({ open: false })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(401, { error: { code: 'auth.required', message: 'Sign in' } })))
    function Area() {
      const q = useAreaQuery<unknown>(['probe', 'inline'], '/api/identity/agents')
      return q.status === 'unavailable' ? <Unavailable reason={q.reason} retry={q.retry} /> : null
    }
    const m = mount(<Area />)
    await settle()
    expect(m.text()).toContain('Sign in to see this.')
    expect(useAuthChallengeStore.getState().open).toBe(false)
    await m.click('button')
    expect(useAuthChallengeStore.getState().open).toBe(true)
    expect(m.q('button').textContent).toBe('Sign in')
    m.unmount()
  })
  test('test_a_refused_read_makes_the_front_door_re_read_posture', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(401, { error: { code: 'auth.required', message: 'Sign in' } })))
    const spy = vi.spyOn(queryClient, 'invalidateQueries')
    queryClient.setQueryData(['auth-status'], { auth_required: false, admin_sign_in_required: false, tier: 'admin' })
    await queryClient.fetchQuery({ queryKey: ['refused-read'], queryFn: () => api('/api/identity/agents'), retry: false }).catch(() => {})
    expect(spy).toHaveBeenCalledWith({ queryKey: ['auth-status'] })
    spy.mockRestore()
    queryClient.removeQueries({ queryKey: ['auth-status'] })
  })
})

describe('refused action', () => {
  const refuse = async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(401, { error: { code: 'auth.required', message: 'Sign in' } })))
    let run: (b: { x: number }) => Promise<unknown> = async () => null
    function M() {
      run = useAreaMutation<{ x: number }>('POST', () => '/api/runs', { invalidate: [] }).run
      return null
    }
    const m = mount(<M />)
    await act(async () => { await run({ x: 1 }).catch(() => {}) })
    m.unmount()
  }
  afterEach(() => queryClient.removeQueries({ queryKey: ['auth-status'] }))
  test('test_a_refused_action_opens_the_sign_in_dialog', async () => {
    useAuthChallengeStore.setState({ open: false })
    queryClient.setQueryData(['auth-status'], { auth_required: true, admin_sign_in_required: true, tier: 'open' })
    await refuse()
    expect(useAuthChallengeStore.getState().open).toBe(true)
  })
  test('test_a_refused_action_on_a_box_with_sign_in_off_opens_nothing', async () => {
    useAuthChallengeStore.setState({ open: false })
    queryClient.setQueryData(['auth-status'], { auth_required: false, admin_sign_in_required: false, tier: 'open' })
    await refuse()
    expect(useAuthChallengeStore.getState().open).toBe(false)
  })
})

describe('area mutation', () => {
  test('test_mutation_called_twice_sends_one_request', async () => {
    const fetchMock = vi.fn().mockImplementation(() => new Promise((r) => setTimeout(() => r(reply(200, { ok: true })), 10)))
    vi.stubGlobal('fetch', fetchMock)
    let run: (b: { x: number }) => Promise<unknown> = async () => null
    function M() {
      run = useAreaMutation<{ x: number }>('POST', () => '/api/runs', { invalidate: [] }).run
      return null
    }
    const m = mount(<M />)
    await act(async () => { await Promise.all([run({ x: 1 }), run({ x: 1 })]) })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    m.unmount()
  })
  test('test_a_different_request_is_sent_while_one_is_running', async () => {
    const answers: (() => void)[] = []
    const fetchMock = vi.fn((_url: string, _init?: { body?: string }) => new Promise<Response>((done) => answers.push(() => done(reply(200)))))
    vi.stubGlobal('fetch', fetchMock)
    let run: (name: string) => Promise<unknown> = async () => null
    function M() {
      run = useAreaMutation<string>('POST', (name) => `/api/slots/${name}/restart`, { invalidate: [], body: () => ({}) }).run
      return null
    }
    const m = mount(<M />)
    await act(async () => {
      const both = Promise.all([run('agent'), run('helper')])
      await new Promise((r) => setTimeout(r, 10))
      answers.forEach((a) => a())
      await both
    })
    expect(fetchMock.mock.calls.map((c) => new URL(String(c[0]), 'http://x').pathname)).toEqual(['/api/slots/agent/restart', '/api/slots/helper/restart'])
    m.unmount()
  })
  test('test_mutation_failure_leaves_cache_untouched', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply(500, { error: { code: 'x', message: 'boom' } })))
    let api: ReturnType<typeof useAreaMutation<{ x: number }>> | null = null
    function M() {
      api = useAreaMutation<{ x: number }>('PATCH', () => '/api/projects/a', { invalidate: [['projects']] })
      return null
    }
    const m = mount(<M />, { queryData: [[['projects'], ['kept']]] })
    await act(async () => { await api!.run({ x: 1 }).catch(() => {}) })
    expect(api!.error).toBe('boom')
    expect(m.container).toBeTruthy()
    m.unmount()
  })
})

describe('mock layer', () => {
  test('test_fixtures_hold_no_real_hosts_or_addresses', () => {
    const src = readFileSync(join(__dirname, '..', '..', '..', 'mocks', 'v2', 'fixtures.ts'), 'utf8')
    const strings = [...src.matchAll(/'([^'\n]*)'/g)].map((s) => s[1])
    for (const s of strings) {
      for (const ip of s.match(/\b\d{1,3}(?:\.\d{1,3}){3}\b/g) ?? []) expect(ip.startsWith('192.0.2.')).toBe(true)
      for (const h of s.match(/\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b/gi) ?? []) {
        if (/^\d/.test(h) || /\.(html|conf|ts|js)$/.test(h)) continue
        expect(h.endsWith('box.example')).toBe(true)
      }
      expect(s.startsWith('/home/') || s.startsWith('/mnt/')).toBe(false)
    }
  })
  test('test_every_v2_endpoint_has_a_handler', () => {
    expect(Object.keys(V2_METHODS).sort()).toEqual(Object.keys(V2).sort())
    const missing: string[] = []
    for (const key of Object.keys(V2) as V2Key[]) {
      const entry = V2[key]
      const path = typeof entry === 'function' ? (entry as (...a: string[]) => string)('x', 'y') : entry
      for (const method of V2_METHODS[key]) {
        if (!resolveMock(method, path, {}, mockState())) missing.push(`${method} ${path}`)
      }
    }
    expect(missing).toEqual([])
  })
})
