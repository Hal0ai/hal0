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

