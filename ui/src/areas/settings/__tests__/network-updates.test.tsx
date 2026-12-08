// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Network } from '../sections/Network'
import { Updates } from '../sections/Updates'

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

const SETTINGS = {
  meta: { schema_version: 3 },
  network: { public_url: null, extra_origins: [] },
  security: { require_auth: true },
  telemetry: { channel: 'stable' },
}

const baseRoutes = (): Record<string, Reply> => ({
  'GET /api/settings': { body: SETTINGS },
  'GET /api/settings/apply-plan': {
    body: {
      apply_classes: ['immediate'],
      registry: {
        'network.public_url': { apply_class: 'immediate', services: [] },
        'network.extra_origins': { apply_class: 'immediate', services: [] },
      },
    },
  },
  'GET /api/services': {
    body: { services: [], mdns: { available: true, hostname: 'hal0', base_advertised: true, advertised: [] } },
  },
  'POST /api/services/mdns': { body: { ok: true, available: true, hostname: 'hal0', base_advertised: true, advertised: [] } },
  'GET /api/updates/state': {
    body: { hal0: { current: '2.0.2', available: '2.0.3', channel: 'stable' }, flm: { current: '0.9.43', source: 'toolbox-image' }, autoCheck: true },
  },
  'GET /api/updates/check': { body: { version: '2.0.3' } },
  'GET /api/settings/fields': {
    body: { fields: [{ path: 'telemetry.channel', group: 'telemetry', label: 'Channel', description: '', type: 'enum', enum: ['stable', 'preview', 'nightly'], constraints: {}, default: 'stable', current: 'stable', secret: false, apply_class: 'immediate', services: [], live_target: null }] },
  },
  'PUT /api/updates/channel': (body) => ({ body: { channel: (body as { channel: string }).channel } }),
})

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

async function clickIn(sel: string): Promise<void> {
  const el = document.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches ${sel}`)
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

beforeEach(() => {
  calls.length = 0
})

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
})

describe('network', () => {
  test('test_invalid_address_rejected_before_pending', async () => {
    stubApi({ ...baseRoutes(), 'POST /api/settings/network': { body: SETTINGS } })
    const m = mount(<Network />)
    await settle()
    await m.type('#se-public_url input', 'not a url')
    await settle()
    expect(calls.some((c) => c.path === '/api/settings/network')).toBe(false)
    expect(m.text()).toContain('That address is not a valid URL')
    m.unmount()
  })

  test('test_address_change_warns_it_can_cut_this_session_and_asks', async () => {
    stubApi({ ...baseRoutes(), 'POST /api/settings/network': { body: SETTINGS } })
    const m = mount(<Network />)
    await settle()
    await m.type('#se-public_url input', 'https://box.example.invalid')
    await settle()
    expect(calls.some((c) => c.path === '/api/settings/network')).toBe(false)
    expect(document.querySelector('.u-modal')).toBeTruthy()
    await clickIn('.u-modal .u-btn-danger')
    await settle()
    const post = calls.find((c) => c.path === '/api/settings/network')
    expect(post?.body).toEqual({ public_url: 'https://box.example.invalid' })
    m.unmount()
  })
})

describe('updates', () => {
  test('test_channel_list_comes_from_the_backend', async () => {
    stubApi({
      ...baseRoutes(),
      'GET /api/settings/fields': {
        body: { fields: [{ path: 'telemetry.channel', group: 'telemetry', label: 'Channel', description: '', type: 'enum', enum: ['stable', 'edge'], constraints: {}, default: 'stable', current: 'stable', secret: false, apply_class: 'immediate', services: [], live_target: null }] },
      },
    })
    const m = mount(<Updates />)
    await settle()
    const options = m.all('.u-seg-opt').map((b) => b.textContent)
    expect(options).toEqual(['stable', 'edge'])
    m.unmount()
  })

  test('test_update_progress_and_failure_with_reason', async () => {
    stubApi({
      ...baseRoutes(),
      'POST /api/updates/apply': { body: { id: 'job-1', state: 'queued', channel: 'stable', version: '2.0.3', created_at: 0, updated_at: 0, error: null } },
      'GET /api/updates/status/job-1': { body: { id: 'job-1', state: 'failed', channel: 'stable', version: '2.0.3', created_at: 0, updated_at: 1, error: 'The signature did not match' } },
    })
    const m = mount(<Updates />)
    await settle()
    await m.click('#se-available .u-btn-primary')
    await settle()
    expect(m.text()).toContain('The signature did not match')
    m.unmount()
  })

  test('test_update_guard_refusal_is_shown_as_the_reason', async () => {
    stubApi({
      ...baseRoutes(),
      'POST /api/updates/apply': { status: 409, body: { error: { code: 'update.refused', message: 'This install is editable' } } },
    })
    const m = mount(<Updates />)
    await settle()
    await m.click('#se-available .u-btn-primary')
    await settle()
    expect(m.text()).toContain('This install is editable')
    m.unmount()
  })

  test('test_rollback_asks_and_reports_when_unavailable', async () => {
    stubApi({
      ...baseRoutes(),
      'POST /api/updates/rollback': { status: 409, body: { error: { code: 'update.no_previous', message: 'No previous version is kept' } } },
    })
    const m = mount(<Updates />)
    await settle()
    await m.click('#se-rollback .u-btn-ghost')
    await settle()
    expect(calls.some((c) => c.path === '/api/updates/rollback')).toBe(false)
    await clickIn('.u-modal .u-btn-danger')
    await settle()
    expect(calls.some((c) => c.path === '/api/updates/rollback')).toBe(true)
    expect(m.text()).toContain('No previous version is kept')
    m.unmount()
  })
})
