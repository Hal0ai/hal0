// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { About } from '../sections/About'
import { BackupReset } from '../sections/BackupReset'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

const calls: { method: string; path: string; body: any }[] = []

function stubApi(routes: Record<string, unknown>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ method, path: url.pathname, body: init?.body ? JSON.parse(String(init.body)) : null })
    const hit = routes[`${method} ${url.pathname}`]
    if (hit === undefined) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    return json(hit)
  }))
}

const HARDWARE = { hostname: 'hal0-box', kernel: 'Linux version 7.0.14', distro: 'Debian 13' }
const UPDATE = { hal0: { current: '2.0.1', channel: 'stable' } }

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })
const q = (sel: string) => document.querySelector<HTMLElement>(sel)
async function click(sel: string) {
  const el = q(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  await act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
}

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
  document.body.innerHTML = ''
})

describe('backup and reset', () => {
  const dead = ['/api/backup', '/api/backup/restore', '/api/settings/reset']

  test('test_backup_page_has_no_control_and_says_so', async () => {
    stubApi({})
    mount(<BackupReset />)
    await settle()
    expect(document.querySelectorAll('button, input, [role="switch"], a').length).toBe(0)
    for (const id of ['#se-backup', '#se-restore', '#se-reset']) {
      expect(q(id)?.textContent).toContain('not available yet')
    }
    expect(document.body.textContent).not.toMatch(/recipe|runner/i)
  })

  test('test_backup_page_calls_no_route', async () => {
    stubApi({})
    mount(<BackupReset />)
    await settle()
    expect(calls.filter((c) => dead.includes(c.path))).toEqual([])
  })
})

describe('about', () => {
  const routes = {
    'GET /api/system/hardware': HARDWARE,
    'GET /api/hardware': HARDWARE,
    'GET /api/updates/state': UPDATE,
    'GET /api/update/state': UPDATE,
    'GET /api/settings': { telemetry: { enabled: false, channel: 'stable' } },
    'PUT /api/settings': { telemetry: { enabled: true, channel: 'stable' } },
    'GET /api/settings/apply-plan': { registry: { 'telemetry.enabled': { apply_class: 'immediate', services: [] } } },
  }

  test('test_about_shows_version_licence_and_real_links', async () => {
    stubApi(routes)
    mount(<About />)
    await settle()
    expect(q('#se-version')?.textContent).toContain('2.0.1')
    expect(q('#se-licence a')?.getAttribute('href')).toBe('https://github.com/hal0ai/hal0/blob/main/LICENSE')
    expect(q('#se-docs a')?.getAttribute('href')).toBe('https://github.com/hal0ai/hal0#readme')
    expect(q('#se-report a')?.getAttribute('href')).toBe('https://github.com/hal0ai/hal0/issues/new')
    expect(document.body.textContent).not.toMatch(/recipe|runner|Build/i)
  })

  test('test_telemetry_switch_writes_the_real_setting', async () => {
    stubApi(routes)
    mount(<About />)
    await settle()
    expect(q('#se-telemetry [role="switch"]')?.getAttribute('aria-checked')).toBe('false')
    await click('#se-telemetry [role="switch"]')
    await settle()
    expect(calls.find((c) => c.method === 'PUT' && c.path === '/api/settings')?.body).toEqual({ telemetry: { enabled: true } })
  })

  test('test_about_copy_has_no_secret_or_key', async () => {
    stubApi(routes)
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    mount(<About />)
    await settle()
    await click('#seAbout .u-iconbtn')
    await settle()
    const copied = String((writeText.mock.calls[0] as unknown[] | undefined)?.[0] ?? '')
    expect(copied).toContain('hal0')
    expect(copied).not.toMatch(/key|secret|token|password|http|\d+\.\d+\.\d+\.\d+:/i)
  })
})
