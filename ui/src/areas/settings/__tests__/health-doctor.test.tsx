// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Health } from '../sections/Health'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown }
const calls: { method: string; path: string }[] = []

function stubApi(routes: Record<string, Reply | (() => Reply)>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ method, path: url.pathname })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    const out = typeof hit === 'function' ? hit() : hit
    return json(out.body ?? {}, out.status ?? 200)
  }))
}

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

const REPORT = {
  verdict: 'warn',
  diagnoses: [
    { id: 'HAL0-OK', severity: 'info', confidence: 'high', summary: 'The API answers', detail: '', fixable: false, evidence: [], next_steps: [] },
    {
      id: 'HAL0-IMG',
      severity: 'fail',
      confidence: 'high',
      summary: 'A slot image failed to pull',
      detail: 'It stays out of date.',
      fixable: false,
      evidence: [],
      next_steps: [{ kind: 'command', label: 'Run: hal0 update', target: 'hal0 update' }],
    },
  ],
}

afterEach(() => {
  vi.unstubAllGlobals()
  calls.length = 0
  document.body.innerHTML = ''
})

describe('Health: the doctor', () => {
  test('test_doctor_does_not_run_until_asked', async () => {
    stubApi({ 'GET /api/services/health': { body: { services: [] } }, 'GET /api/services': { body: { services: [] } } })
    const m = mount(<Health />)
    await settle()
    expect(calls.some((c) => c.path === '/api/doctor')).toBe(false)
    expect(m.text()).toContain('The doctor has not run yet.')
  })

  test('test_doctor_run_shows_verdict_findings_and_next_steps', async () => {
    stubApi({
      'GET /api/services/health': { body: { services: [] } },
      'GET /api/services': { body: { services: [] } },
      'GET /api/doctor': { body: REPORT },
    })
    const m = mount(<Health />)
    await settle()
    await m.click('#se-doctor-run .u-btn')
    await settle()
    expect(m.text()).toContain('Verdict: warn')
    expect(m.text()).toContain('A slot image failed to pull')
    expect(m.text()).toContain('Run: hal0 update')
    expect(m.text()).toContain('Failing')
    // an info row is a pass, not a finding
    expect(m.text()).not.toContain('The API answers')
  })

  test('test_refresh_does_not_run_the_doctor', async () => {
    stubApi({ 'GET /api/services/health': { body: { services: [] } }, 'GET /api/services': { body: { services: [] } } })
    const m = mount(<Health />)
    await settle()
    await m.click('#se-run .u-btn')
    await settle()
    expect(calls.some((c) => c.path === '/api/doctor')).toBe(false)
    expect(m.text()).toContain('The doctor has not run yet.')
    expect(m.text()).not.toContain('Run checks')
  })

  test('test_warning_and_failure_are_told_apart_by_word', async () => {
    stubApi({
      'GET /api/services/health': { body: { services: [] } },
      'GET /api/services': { body: { services: [] } },
      'GET /api/doctor': { body: { verdict: 'fail', diagnoses: [{ ...REPORT.diagnoses[1] }, { ...REPORT.diagnoses[1], id: 'HAL0-W', severity: 'warn', summary: 'Capability slots' }] } },
    })
    const m = mount(<Health />)
    await settle()
    await m.click('#se-doctor-run .u-btn')
    await settle()
    expect(m.text()).toContain('Failing')
    expect(m.text()).toContain('Warning')
  })

  test('test_doctor_failure_is_reported', async () => {
    stubApi({
      'GET /api/services/health': { body: { services: [] } },
      'GET /api/services': { body: { services: [] } },
      'GET /api/doctor': { status: 500, body: { error: { code: 'doctor.failed', message: 'The doctor crashed' } } },
    })
    const m = mount(<Health />)
    await settle()
    await m.click('#se-doctor-run .u-btn')
    await settle()
    expect(m.text()).toContain('The doctor crashed')
  })
})
