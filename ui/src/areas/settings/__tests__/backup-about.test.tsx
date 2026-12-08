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
async function type(sel: string, value: string) {
  const el = q(sel) as HTMLInputElement | null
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

describe('backup', () => {
  const routes = {
    'GET /api/system/hardware': HARDWARE,
    'GET /api/hardware': HARDWARE,
    'POST /api/backup': { settings: {} },
    'POST /api/backup/restore': { changes: [{ key: 'network.public_url', from: 'a', to: 'b' }, { key: 'telemetry.channel', from: 'stable', to: 'nightly' }] },
    'POST /api/settings/reset': {},
  }

  test('test_backup_excludes_keys_by_default', async () => {
    stubApi(routes)
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} }))
    mount(<BackupReset />)
    await settle()
    await click('#se-backup .u-btn-primary')
    await settle()
    expect(calls.find((c) => c.path === '/api/backup')?.body).toEqual({ include_keys: false })
  })

  test('test_including_keys_asks_and_says_what_that_means_in_a_tip', async () => {
    stubApi(routes)
    mount(<BackupReset />)
    await settle()
    const tip = q('#se-bkkeys .se-row-label b')?.getAttribute('data-tip') ?? ''
    expect(tip).toContain('sign in as you')
    expect(q('#se-bkkeys [role="switch"]')?.getAttribute('aria-checked')).toBe('false')
  })

  test('test_restore_review_lists_what_will_change', async () => {
    stubApi(routes)
    mount(<BackupReset />)
    await settle()
    await click('#se-restore .u-btn')
    await settle()
    const input = q('.u-modal input[type="file"]') as HTMLInputElement
    const file = new File([JSON.stringify({ settings: {} })], 'b.json', { type: 'application/json' })
    Object.defineProperty(input, 'files', { value: [file] })
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })) })
    await settle()
    expect(q('.u-modal')?.textContent).toContain('network.public_url')
    expect(q('.u-modal')?.textContent).toContain('changes 2 settings')
    // The dry run changed nothing.
    expect(calls.filter((c) => c.path === '/api/backup/restore').every((c) => c.body.dry_run === true)).toBe(true)
    await click('#se-restore-ok .u-btn')
    await settle()
    expect(calls.filter((c) => c.path === '/api/backup/restore').pop()?.body.dry_run).toBe(false)
  })

  test('test_reset_needs_exact_typed_name', async () => {
    stubApi(routes)
    mount(<BackupReset />)
    await settle()
    await click('#se-reset-btn .u-btn')
    await settle()
    const ok = () => q('.u-modal .u-btn-danger') as HTMLButtonElement
    await type('.u-modal input', 'hal0')
    expect(ok().disabled).toBe(true)
    await type('.u-modal input', 'hal0-box')
    expect(ok().disabled).toBe(false)
    await click('.u-modal .u-btn-danger')
    await settle()
    expect(calls.some((c) => c.path === '/api/settings/reset')).toBe(true)
  })
})

describe('about', () => {
  test('test_about_copy_has_no_secret_or_key', async () => {
    stubApi({
      'GET /api/system/hardware': HARDWARE,
      'GET /api/hardware': HARDWARE,
      'GET /api/updates/state': UPDATE,
      'GET /api/update/state': UPDATE,
    })
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    mount(<About />)
    await settle()
    await click('#seAbout .u-btn')
    await settle()
    const copied = String((writeText.mock.calls[0] as unknown[] | undefined)?.[0] ?? '')
    expect(copied).toContain('hal0')
    expect(copied).not.toMatch(/key|secret|token|password|http|\d+\.\d+\.\d+\.\d+:/i)
  })
})
