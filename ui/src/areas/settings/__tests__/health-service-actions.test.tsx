// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Health } from '../sections/Health'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown }
const calls: { method: string; path: string; body: unknown }[] = []

function stubApi(routes: Record<string, Reply | (() => Reply)>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ method, path: url.pathname, body: init?.body ? JSON.parse(String(init.body)) : null })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    const out = typeof hit === 'function' ? hit() : hit
    return json(out.body ?? {}, out.status ?? 200)
  }))
}

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

const svc = (id: string, name: string, actions: string[]) => ({
  id, name, description: '', managed: true, unit: `hal0-${id}.service`, unit_state: null, up: true, detail: '', stat: null, url: null, mdns_url: null, loopback_port: null, actions,
})
const SERVICES = { services: [svc('memory', 'Memory', ['start', 'stop', 'restart'])], mdns: { available: false } }
const healthWith = (up: boolean) => ({ services: [{ id: 'memory', name: 'Memory', up, state: up ? 'up' : 'down', detail: '', url: null, stat: null }] })
const actionCalls = () => calls.filter((c) => c.method === 'POST' && c.path === '/api/services/memory/action')

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
  document.body.innerHTML = ''
})

const buttonLabelled = (label: string) => [...document.querySelectorAll<HTMLElement>('.se-hrow .acts button[aria-label]')].find((b) => b.getAttribute('aria-label')?.startsWith(`${label} `))

describe('Health: start, stop and restart', () => {
  test('test_start_runs_without_asking_when_the_service_is_down', async () => {
    stubApi({
      'GET /api/services/health': { body: healthWith(false) },
      'GET /api/services': { body: SERVICES },
      'POST /api/services/memory/action': { body: { id: 'memory', unit: 'hal0-memory.service', action: 'start', ok: true, active: true, message: 'started' } },
    })
    mount(<Health />)
    await settle()
    await act(async () => { buttonLabelled('Start')!.click() })
    await settle()
    expect(actionCalls().map((c) => c.body)).toEqual([{ action: 'start' }])
    expect(document.querySelector('.u-modal')).toBeNull()
  })

  test('test_stop_and_restart_ask_first', async () => {
    stubApi({
      'GET /api/services/health': { body: healthWith(true) },
      'GET /api/services': { body: SERVICES },
      'POST /api/services/memory/action': { body: { id: 'memory', unit: 'hal0-memory.service', action: 'stop', ok: true, active: false, message: 'stopped' } },
    })
    mount(<Health />)
    await settle()
    await act(async () => { buttonLabelled('Stop')!.click() })
    await settle()
    expect(document.body.textContent).toContain('Stop Memory?')
    expect(actionCalls().length).toBe(0)
    await act(async () => { buttonLabelled('Restart')!.click() })
    await settle()
    expect(document.body.textContent).toContain('Restart Memory?')
    expect(actionCalls().length).toBe(0)
  })

  test('test_confirmed_restart_posts_the_action', async () => {
    stubApi({
      'GET /api/services/health': { body: healthWith(true) },
      'GET /api/services': { body: SERVICES },
      'POST /api/services/memory/action': { body: { id: 'memory', unit: 'hal0-memory.service', action: 'restart', ok: true, active: true, message: 'restarted' } },
    })
    mount(<Health />)
    await settle()
    await act(async () => { buttonLabelled('Restart')!.click() })
    await settle()
    await act(async () => { document.querySelector<HTMLElement>('.u-modal .u-btn-primary, .u-modal .u-btn-danger')!.click() })
    await settle()
    expect(actionCalls().map((c) => c.body)).toEqual([{ action: 'restart' }])
  })

  test('test_route_refusal_is_reported_and_the_row_stays', async () => {
    stubApi({
      'GET /api/services/health': { body: healthWith(false) },
      'GET /api/services': { body: SERVICES },
      'POST /api/services/memory/action': { status: 400, body: { error: { code: 'services.action_not_allowed', message: 'That action is not allowed' } } },
    })
    const m = mount(<Health />)
    await settle()
    await act(async () => { buttonLabelled('Start')!.click() })
    await settle()
    expect(m.text()).toContain('That action is not allowed')
    expect(m.all('.se-hrow').length).toBe(1)
  })

  test('test_ok_false_answer_is_reported', async () => {
    stubApi({
      'GET /api/services/health': { body: healthWith(false) },
      'GET /api/services': { body: SERVICES },
      'POST /api/services/memory/action': { body: { id: 'memory', unit: 'hal0-memory.service', action: 'start', ok: false, active: false, message: 'Unit failed to start' } },
    })
    const m = mount(<Health />)
    await settle()
    await act(async () => { buttonLabelled('Start')!.click() })
    await settle()
    expect(m.text()).toContain('Unit failed to start')
  })
})
