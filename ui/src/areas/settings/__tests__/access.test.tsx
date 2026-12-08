// @vitest-environment happy-dom
import { act } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { KeysTable } from '../KeysTable'
import { Access } from '../sections/Access'

const T = '2026-12-08T09:00:00Z'
const NOW = new Date('2026-12-08T12:00:00Z')

const grants = (over: Record<string, unknown> = {}) => ({
  slots: ['agent'],
  default_slot: 'agent',
  shared: 'read',
  private_read: true,
  private_write: false,
  tools: ['hal0-memory'],
  may_run: [],
  ...over,
})

const AGENTS = [
  { name: 'hal0', kind: 'hermes-profile', created_at: T, grants: grants() },
  { name: 'builder', kind: 'hermes-profile', created_at: T, grants: grants({ slots: ['code'] }) },
]

const INSTALLS = [
  {
    id: 'inst-1', agent: 'hal0', label: 'laptop', created_at: T, last_seen: '2026-12-08T11:40:00Z',
    revoked_at: null, memory_mode: 'hooks', via: 'plugin', has_model_key: true, fingerprint: 'a1b2', headless: false,
  },
  {
    id: 'inst-2', agent: 'builder', label: 'build box', created_at: T, last_seen: '2026-06-01T09:00:00Z',
    revoked_at: null, memory_mode: 'tools-only', via: 'key', has_model_key: false, fingerprint: 'c3d4', headless: true,
  },
]

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown } | ((body: unknown) => { status?: number; body?: unknown })

const calls: { method: string; path: string; body: unknown }[] = []

function stubApi(routes: Record<string, Reply>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : null
    calls.push({ method, path: url.pathname, body })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    const out = typeof hit === 'function' ? hit(body) : hit
    return json(out.body ?? {}, out.status ?? 200)
  }))
}

const baseRoutes = (): Record<string, Reply> => ({
  'GET /api/identity/agents': { body: { agents: AGENTS } },
  'GET /api/identity/agents/hal0/installs': { body: { installs: [INSTALLS[0]] } },
  'GET /api/identity/agents/builder/installs': { body: { installs: [INSTALLS[1]] } },
  'GET /api/settings/apply-plan': {
    body: { apply_classes: ['immediate'], registry: { 'security.require_auth': { apply_class: 'immediate', services: [] } } },
  },
  'GET /api/auth/status': {
    body: { auth_required: true, has_admin_key: true, lan_exposed: false, admin_gated: true, admin_sign_in_required: false, tier: 'admin' },
  },
  'GET /api/auth/exposure': {
    body: { classes: ['open', 'admin'], rules: [{ label: 'Sign-in status', auth_class: 'open', methods: ['GET'], pattern: '/api/auth/status', kind: 'exact' }], open_allowlist: [] },
  },
  'PUT /api/auth/require': (body) => ({ body: { require_auth: (body as { require_auth: boolean }).require_auth, tier: 'admin' } }),
})

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

async function clickIn(sel: string): Promise<void> {
  const el = document.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches ${sel}`)
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

let qc: QueryClient | null = null
function Grab() {
  qc = useQueryClient()
  return null
}

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
})

describe('access', () => {
  test('test_sign_in_is_on_by_default_and_turning_it_off_asks', async () => {
    stubApi(baseRoutes())
    const m = mount(
      <>
        <Access />
        <Grab />
      </>,
    )
    await settle()
    const sw = m.q('[role=switch]')
    expect(sw.getAttribute('aria-checked')).toBe('true')
    await m.click('[role=switch]')
    await settle()
    // The ask is a modal, so the confirmation only happens after it is confirmed.
    expect(calls.filter((c) => c.path === '/api/auth/require').length).toBe(0)
    const confirm = document.querySelector('.u-modal .u-btn-danger')
    expect(confirm).toBeTruthy()
    await clickIn('.u-modal .u-btn-danger')
    await settle()
    const put = calls.find((c) => c.method === 'PUT' && c.path === '/api/auth/require')
    expect(put?.body).toEqual({ require_auth: false })
    m.unmount()
  })

  test('test_one_row_per_install_across_all_agents', async () => {
    stubApi(baseRoutes())
    const m = mount(<KeysTable now={NOW} />)
    await settle()
    const rows = m.all('.u-list-row[data-list=keys]:not(.u-list-head)')
    expect(rows.length).toBe(2)
    expect(m.text()).toContain('laptop')
    expect(m.text()).toContain('build box')
    m.unmount()
  })

  test('test_no_state_word_and_fingerprint_only_in_tip', async () => {
    stubApi(baseRoutes())
    const m = mount(<KeysTable now={NOW} />)
    await settle()
    const row = m.all('.u-list-row[data-list=keys]:not(.u-list-head)')[0]
    expect(row.innerText).not.toContain('a1b2')
    expect(row.innerText.toLowerCase()).not.toMatch(/\b(active|revoked|ok|loaded)\b/)
    const cell = row.querySelector('[data-col=install]')
    expect(cell?.getAttribute('data-tip')).toContain('a1b2')
    m.unmount()
  })

  test('test_unused_90_days_is_a_warn_mark', async () => {
    stubApi(baseRoutes())
    const m = mount(<KeysTable now={NOW} />)
    await settle()
    const rows = m.all('.u-list-row[data-list=keys]:not(.u-list-head)')
    const fresh = rows[0].querySelector('.u-mark')
    const stale = rows[1].querySelector('.u-mark')
    expect(fresh?.className).toContain('u-mark-ok')
    expect(stale?.className).toContain('u-mark-warn')
    expect(stale?.getAttribute('data-tip')).toBe('Unused for 90 days')
    m.unmount()
  })

  test('test_revoked_key_has_no_restore_button', async () => {
    const revoked = { ...INSTALLS[1], revoked_at: '2026-12-01T00:00:00Z' }
    stubApi({ ...baseRoutes(), 'GET /api/identity/agents/builder/installs': { body: { installs: [revoked] } } })
    const m = mount(<KeysTable now={NOW} />)
    await settle()
    expect(m.all('[aria-label="Restore"]').length).toBe(0)
    m.unmount()
  })

  test('test_revoke_from_here_updates_the_agents_area_cache', async () => {
    stubApi({
      ...baseRoutes(),
      'POST /api/identity/installs/inst-1/revoke': { body: { ...INSTALLS[0], revoked_at: T } },
    })
    const m = mount(
      <>
        <KeysTable now={NOW} />
        <Grab />
      </>,
      { queryData: [[['agents', 'hal0'], { name: 'hal0' }]] },
    )
    await settle()
    const seeded = qc!.getQueryCache().findAll({ queryKey: ['agents'] })
    expect(seeded.length).toBeGreaterThan(0)
    await m.click('.u-list-row[data-list=keys]:not(.u-list-head) [aria-label=Revoke]')
    await settle()
    await clickIn('.u-modal .u-btn-danger')
    await settle()
    expect(calls.some((c) => c.method === 'POST' && c.path === '/api/identity/installs/inst-1/revoke')).toBe(true)
    expect(qc!.getQueryCache().findAll({ queryKey: ['agents'] }).every((q) => q.state.isInvalidated)).toBe(true)
    m.unmount()
  })

  test('test_key_not_in_query_cache_or_storage', async () => {
    const KEY = 'h0_0123456789abcdef'
    stubApi({
      ...baseRoutes(),
      'POST /api/identity/installs/inst-1/rotate': { body: { ...INSTALLS[0], key: KEY } },
    })
    const m = mount(
      <>
        <KeysTable now={NOW} />
        <Grab />
      </>,
    )
    await settle()
    await m.click('.u-list-row[data-list=keys]:not(.u-list-head) [aria-label=Rotate]')
    await settle()
    expect(document.querySelector('.se-key')?.textContent).toBe(KEY)
    const cached = JSON.stringify(qc!.getQueryCache().getAll().map((q) => q.state.data))
    expect(cached).not.toContain(KEY)
    expect(JSON.stringify(window.localStorage)).not.toContain(KEY)
    expect(window.location.href).not.toContain(KEY)
    m.unmount()
  })

  test('test_key_gone_after_close', async () => {
    const KEY = 'h0_0123456789abcdef'
    stubApi({
      ...baseRoutes(),
      'POST /api/identity/installs/inst-1/rotate': { body: { ...INSTALLS[0], key: KEY } },
    })
    const m = mount(<KeysTable now={NOW} />)
    await settle()
    await m.click('.u-list-row[data-list=keys]:not(.u-list-head) [aria-label=Rotate]')
    await settle()
    expect(document.querySelector('.se-key')).toBeTruthy()
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    expect(document.querySelector('.se-key')).toBeNull()
    expect(document.body.textContent).not.toContain(KEY)
    m.unmount()
  })
})
