// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Updates } from '../sections/Updates'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown }
const calls: { method: string; path: string; body: unknown }[] = []

function stubApi(routes: Record<string, Reply>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ method, path: url.pathname, body: init?.body ? JSON.parse(String(init.body)) : null })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    return json(hit.body ?? {}, hit.status ?? 200)
  }))
}

const FIELDS = { fields: [{ path: 'telemetry.channel', group: 'telemetry', label: 'Channel', description: '', type: 'enum', enum: ['stable', 'nightly'], constraints: {}, default: 'stable', current: 'stable', secret: false, apply_class: 'immediate', services: [], live_target: null }] }

const routes = (hal0: Record<string, unknown> = {}): Record<string, Reply> => ({
  'GET /api/settings/fields': { body: FIELDS },
  'GET /api/updates/state': { body: { hal0: { current: '2.0.2', available: null, channel: 'stable', ...hal0 }, autoCheck: true } },
  'GET /api/updates/components': {
    body: {
      pending: 1,
      components: [
        { id: 'hermes', name: 'Hermes', kind: 'venv', installed: '0.9.1', pinned: '0.9.2', status: 'pending', note: null, error: null },
        { id: 'memory', name: 'Memory', kind: 'venv', installed: '1.4.0', pinned: '1.4.0', status: 'converged', note: null, error: null },
      ],
    },
  },
})

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

async function typeIn(sel: string, value: string): Promise<void> {
  const el = document.querySelector<HTMLInputElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
  document.body.innerHTML = ''
})

describe('Updates: pin, withdrawn release, components', () => {
  test('test_pin_asks_then_applies_that_version', async () => {
    stubApi({
      ...routes(),
      'POST /api/updates/apply': { body: { id: 'job-1', state: 'queued', channel: 'stable', version: '2.0.1', created_at: 0, updated_at: 0, error: null } },
      'GET /api/updates/status/job-1': { body: { id: 'job-1', state: 'applied', channel: 'stable', version: '2.0.1', created_at: 0, updated_at: 1, error: null } },
    })
    mount(<Updates />)
    await settle()
    await typeIn('#se-pin input', '2.0.1')
    await act(async () => { document.querySelector<HTMLElement>('#se-pin .u-btn')!.click() })
    await settle()
    expect(document.body.textContent).toContain('Install version 2.0.1?')
    expect(calls.some((c) => c.path === '/api/updates/apply')).toBe(false)
    await act(async () => { document.querySelector<HTMLElement>('.u-modal .u-btn-primary, .u-modal .u-btn-danger')!.click() })
    await settle()
    expect(calls.filter((c) => c.path === '/api/updates/apply').map((c) => c.body)).toEqual([{ version: '2.0.1' }])
  })

  test('test_pin_refusal_is_shown_as_the_reason', async () => {
    stubApi({
      ...routes(),
      'POST /api/updates/apply': { status: 409, body: { error: { code: 'update.refused', message: 'That version is not on this channel' } } },
    })
    const m = mount(<Updates />)
    await settle()
    await typeIn('#se-pin input', '9.9.9')
    await act(async () => { document.querySelector<HTMLElement>('#se-pin .u-btn')!.click() })
    await settle()
    await act(async () => { document.querySelector<HTMLElement>('.u-modal .u-btn-primary, .u-modal .u-btn-danger')!.click() })
    await settle()
    expect(document.body.textContent).toContain('That version is not on this channel')
    m.unmount()
  })

  test('test_pin_button_is_off_until_a_version_is_typed', async () => {
    stubApi(routes())
    mount(<Updates />)
    await settle()
    await act(async () => { document.querySelector<HTMLElement>('#se-pin .u-btn')!.click() })
    await settle()
    expect(document.querySelector('.u-modal')).toBeNull()
  })

  test('test_withdrawn_latest_release_is_named_with_its_reason', async () => {
    stubApi(routes({ revoked: true, revoked_version: '2.0.3', revoked_reason: 'Broke the installer' }))
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).toContain('Latest release withdrawn')
    expect(m.text()).toContain('2.0.3')
    expect(m.text()).toContain('Broke the installer')
  })

  test('test_no_withdrawn_row_when_the_latest_stands', async () => {
    stubApi(routes())
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).not.toContain('Latest release withdrawn')
  })

  test('test_component_list_shows_installed_and_the_pin_that_differs', async () => {
    stubApi(routes())
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).toContain('Hermes')
    expect(m.text()).toContain('0.9.1')
    expect(m.text()).toContain('This build wants 0.9.2')
    expect(m.text()).toContain('1.4.0')
    expect(m.text()).not.toContain('This build wants 1.4.0')
  })

  test('test_component_list_failure_is_reported', async () => {
    stubApi({ ...routes(), 'GET /api/updates/components': { status: 500, body: { error: { code: 'x', message: 'boom' } } } })
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).toContain('The component list did not load.')
  })
  test('test_pinning_the_withdrawn_version_warns_in_the_confirm', async () => {
    stubApi(routes({ revoked: true, revoked_version: '2.0.3', revoked_reason: 'Broke the installer' }))
    mount(<Updates />)
    await settle()
    await typeIn('#se-pin input', '2.0.3')
    await act(async () => { document.querySelector<HTMLElement>('#se-pin .u-btn')!.click() })
    await settle()
    expect(document.body.textContent).toContain('was withdrawn by its maintainers')
  })

  test('test_pin_row_says_why_install_is_off', async () => {
    stubApi(routes())
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).toContain('Type a version to install it.')
  })

  test('test_pin_field_is_validated_with_a_visible_reason', async () => {
    stubApi(routes())
    const m = mount(<Updates />)
    await settle()
    const off = () => document.querySelector<HTMLButtonElement>('#se-pin .u-btn')!.disabled
    for (const [typed, reason] of [['abc', 'Not a version number.'], ['1.9', 'Not a version number.'], ['v2.0.1', 'Not a version number.'], ['2.0.2', 'Already installed.']] as const) {
      await typeIn('#se-pin input', typed)
      expect([typed, off(), m.text().includes(reason)]).toEqual([typed, true, true])
    }
    for (const ok of ['2.0.3', '2.1.0-rc.1', '2.1.0-beta.0', '2.1.0-nightly.20261201']) {
      await typeIn('#se-pin input', ok)
      expect([ok, off()]).toEqual([ok, false])
    }
  })

  test('test_component_pin_digest_stays_out_of_the_words', async () => {
    const r = routes()
    r['GET /api/updates/components'] = { body: { pending: 1, components: [{ id: 'memory-decision', name: 'Memory decision model', kind: 'venv', installed: null, pinned: 'e2c789026dfd (pins dd31bb21)', status: 'not-installed', note: null, error: null }] } }
    stubApi(r)
    const m = mount(<Updates />)
    await settle()
    expect(m.text()).toContain('Not installed')
    expect(m.text()).toContain('This build wants e2c789026dfd')
    expect(m.text()).not.toContain('dd31bb21')
  })
})
