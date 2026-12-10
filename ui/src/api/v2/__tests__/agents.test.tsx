// @vitest-environment happy-dom
import { act, useState } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { isStale, usePluginHealth, useAddInstall, useInstalls, useRevokeInstall, useRotateInstall, validAgentName } from '../agents'
import type { Install } from '../types'

const install = (over: Partial<Install> = {}): Install => ({
  id: 'inst-1',
  agent: 'claude-code',
  label: 'laptop',
  created_at: '2026-12-08T09:00:00Z',
  last_seen: '2026-12-08T11:40:00Z',
  revoked_at: null,
  memory_mode: 'hooks',
  via: 'signin',
  has_model_key: false,
  fingerprint: 'a1b2',
  headless: false,
  ...over,
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

afterEach(() => vi.unstubAllGlobals())

describe('agent names', () => {
  test('test_agent_name_rule_matches_backend', () => {
    expect(validAgentName('hal0')).toBe(true)
    expect(validAgentName('a' + 'b'.repeat(31))).toBe(true)
    expect(validAgentName('a' + 'b'.repeat(32))).toBe(false)
    expect(validAgentName('0abc')).toBe(false)
    expect(validAgentName('Hal0')).toBe(false)
    expect(validAgentName('two words')).toBe(false)
    expect(validAgentName('')).toBe(false)
  })
})

describe('install age', () => {
  test('test_is_stale_at_90_days_and_never_for_revoked', () => {
    const now = new Date('2026-12-08T09:00:00Z')
    const ninetyDaysAgo = new Date(now.getTime() - 90 * 24 * 60 * 60 * 1000).toISOString()
    const eightyNineDaysAgo = new Date(now.getTime() - 89 * 24 * 60 * 60 * 1000).toISOString()
    expect(isStale(install({ last_seen: ninetyDaysAgo }), now)).toBe(true)
    expect(isStale(install({ last_seen: eightyNineDaysAgo }), now)).toBe(false)
    expect(isStale(install({ last_seen: ninetyDaysAgo, revoked_at: '2026-12-01T09:00:00Z' }), now)).toBe(false)
    expect(isStale(install({ last_seen: null, created_at: ninetyDaysAgo }), now)).toBe(true)
    expect(isStale(install({ last_seen: null, created_at: eightyNineDaysAgo }), now)).toBe(false)
  })
})

describe('the generic key', () => {
  test('test_add_install_result_not_written_to_query_cache', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(json({ id: 'inst-9', agent: 'claude-code', label: 'laptop', key: 'h0k_secret_value', warning: 'shown once' })))
    let client!: QueryClient
    let add!: (b: { label: string; memory_mode: 'hooks' | 'tools-only' }) => Promise<unknown>
    function Probe() {
      client = useQueryClient()
      add = useAddInstall('claude-code').run
      return null
    }
    const m = mount(<Probe />)
    await act(async () => { await add({ label: 'laptop', memory_mode: 'tools-only' }) })
    const cache = JSON.stringify(client.getQueryCache().getAll().map((q) => q.state.data))
    expect(cache).not.toContain('h0k_secret_value')
    expect(localStorage.getItem('h0k_secret_value')).toBeNull()
    m.unmount()
  })

  test('test_rotate_result_not_written_to_query_cache', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(json({ id: 'inst-9', agent: 'claude-code', label: 'laptop', key: 'h0k_rotated_value', warning: 'shown once' })))
    let client!: QueryClient
    let rotate!: (b: { id: string }) => Promise<unknown>
    function Probe() {
      client = useQueryClient()
      rotate = useRotateInstall('claude-code').run
      return null
    }
    const m = mount(<Probe />)
    await act(async () => { await rotate({ id: 'inst-9' }) })
    const cache = JSON.stringify(client.getQueryCache().getAll().map((q) => q.state.data))
    expect(cache).not.toContain('h0k_rotated_value')
    m.unmount()
  })
})

describe('installs', () => {
  test('test_revoke_invalidates_installs_list', async () => {
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        calls.push(`${method} ${url}`)
        if (method === 'GET') return Promise.resolve(json({ installs: [] }))
        return Promise.resolve(json({ id: 'inst-1', revoked_at: '2026-12-08T12:00:00Z' }))
      }),
    )
    let revoke!: (b: { id: string }) => Promise<unknown>
    function Probe() {
      const installs = useInstalls('claude-code')
      revoke = useRevokeInstall('claude-code').run
      return <span id="s">{installs.status}</span>
    }
    const m = mount(<Probe />)
    await settle()
    expect(m.q('#s').textContent).toBe('ok')
    await act(async () => { await revoke({ id: 'inst-1' }) })
    await settle()
    const reads = calls.filter((c) => c === 'GET /api/identity/agents/claude-code/installs')
    expect(reads.length).toBeGreaterThanOrEqual(2)
    expect(calls).toContain('POST /api/identity/installs/inst-1/revoke')
    m.unmount()
  })
})

describe('plugin health (#4639)', () => {
  function Probe({ label }: { label: string }) {
    const h = usePluginHealth('worker')
    return <span data-probe={label}>{h.status}</span>
  }
  function Harness() {
    const [second, setSecond] = useState(false)
    return (
      <>
        <Probe label="first" />
        {second ? <Probe label="second" /> : null}
        <button type="button" onClick={() => setSecond(true)}>more</button>
      </>
    )
  }

  test('a 404 is "not reported yet" and is not asked again when another card mounts', async () => {
    const fetchMock = vi.fn(async () => json({ error: { code: 'not_found', message: 'no plugin health reported by worker' } }, 404))
    vi.stubGlobal('fetch', fetchMock)
    const m = mount(<Harness />)
    await settle()
    expect(m.q('[data-probe="first"]')?.textContent).toBe('unavailable')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    await act(async () => { (m.q('button') as HTMLElement).click() })
    await settle()
    expect(m.q('[data-probe="second"]')?.textContent).toBe('unavailable')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    m.unmount()
  })

  test('a report reads back as ok', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ agent: 'worker', pieces: { runs: 'ok' } })))
    const m = mount(<Probe label="one" />)
    await settle()
    expect(m.q('[data-probe="one"]')?.textContent).toBe('ok')
    m.unmount()
  })
})
