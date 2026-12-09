// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { Health } from '../sections/Health'
import { Secrets } from '../sections/Secrets'

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

type Reply = { status?: number; body?: unknown }

const calls: { method: string; path: string; body: unknown }[] = []

function stubApi(routes: Record<string, Reply | (() => Reply)>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://box.example')
    const method = (init?.method ?? 'GET').toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : null
    calls.push({ method, path: url.pathname, body })
    const hit = routes[`${method} ${url.pathname}`]
    if (!hit) return json({ error: { code: 'not_found', message: 'Not found' } }, 404)
    const out = typeof hit === 'function' ? hit() : hit
    if (out.status === 204) return new Response(null, { status: 204 })
    return json(out.body ?? {}, out.status ?? 200)
  }))
}

const SECRETS = {
  secrets: [
    { name: 'HF_TOKEN', set: true, masked: '••••9f2a', updated_at: '2026-12-01T10:00:00Z' },
    { name: 'HAL0_API_KEY', set: true, masked: '••••0000', updated_at: null, protected: true },
  ],
}

const SERVICES = {
  services: [
    { id: 'slot-images', name: 'Slot images', description: '', managed: true, unit: 'hal0-slots.service', unit_state: null, up: false, detail: '', stat: null, url: null, mdns_url: null, loopback_port: null, actions: [] },
    { id: 'orphan', name: 'Orphan', description: '', managed: false, unit: null, unit_state: null, up: false, detail: '', stat: null, url: null, mdns_url: null, loopback_port: null, actions: [] },
  ],
  mdns: { available: false },
}

const HEALTH_DOWN = {
  services: [
    { id: 'memory', name: 'Memory', up: true, detail: 'Answered a test recall', url: null, stat: null },
    { id: 'slot-images', name: 'Slot images', up: false, detail: 'One image failed to pull', url: null, stat: null },
    { id: 'orphan', name: 'Orphan', up: false, detail: 'No unit', url: null, stat: null },
  ],
}

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

async function clickIn(sel: string): Promise<void> {
  const el = document.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  await act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
}

async function pickKind(value: string): Promise<void> {
  const el = document.querySelector<HTMLSelectElement>('.u-modal select')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(el, value)
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
}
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

describe('secrets', () => {
  test('test_saved_secret_value_is_never_rendered_or_cached', async () => {
    stubApi({
      'GET /api/secrets': { body: SECRETS },
      'PUT /api/secrets/NEW_KEY': { status: 204 },
    })
    const m = mount(<Secrets />)
    await settle()
    await m.click('.u-btn-primary')
    await settle()
    await pickKind('CUSTOM')
    await typeIn('.u-modal input[type="password"]', 'hunter2-value')
    await typeIn('.u-modal input:not([type="password"])', 'NEW_KEY')
    await clickIn('.u-modal .u-btn-primary')
    await settle()
    expect(calls.some((c) => c.method === 'PUT' && c.path === '/api/secrets/NEW_KEY')).toBe(true)
    expect(document.body.textContent).not.toContain('hunter2-value')
    expect(document.body.querySelector<HTMLInputElement>('input[type="password"]')).toBeNull()
  })

  test('test_add_secret_disabled_primary_says_why_and_presets_check_shape', async () => {
    stubApi({ 'GET /api/secrets': { body: SECRETS }, 'PUT /api/secrets/HF_TOKEN': { status: 204 } })
    const m = mount(<Secrets />)
    await settle()
    await m.click('.u-btn-primary')
    await settle()
    const primary = () => document.querySelector<HTMLButtonElement>('.u-modal .u-ov-foot .u-btn-primary')!
    await pickKind('GROQ_API_KEY')
    expect(primary().disabled).toBe(true)
    expect(document.querySelector('.u-ov-why')?.textContent).toContain('value')
    await typeIn('.u-modal input[type="password"]', 'nope')
    expect(document.querySelector('.u-field-error')?.textContent).toContain('gsk_')
    await typeIn('.u-modal input[type="password"]', 'sk-ant-abc')
    expect((document.querySelector('.u-modal select') as HTMLSelectElement).value).toBe('ANTHROPIC_API_KEY')
  })

  test('test_replace_field_is_a_password_input_and_clears_on_close', async () => {
    stubApi({ 'GET /api/secrets': { body: SECRETS } })
    const m = mount(<Secrets />)
    await settle()
    await m.click('#se-hugging-face-token button:first-of-type')
    await settle()
    const field = document.querySelector('.u-modal input[type="password"]') as HTMLInputElement
    expect(field.type).toBe('password')
    await typeIn('.u-modal input[type="password"]', 'typed-secret')
    await clickIn('.u-modal .u-btn-ghost')
    await settle()
    await m.click('#se-hugging-face-token button:first-of-type')
    await settle()
    expect((document.querySelector('.u-modal input[type="password"]') as HTMLInputElement).value).toBe('')
  })

  test('test_protected_secret_has_no_replace_button_and_no_invented_readers', async () => {
    stubApi({ 'GET /api/secrets': { body: { secrets: [SECRETS.secrets[1]] } } })
    const m = mount(<Secrets />)
    await settle()
    expect(m.all('[aria-label="Replace"]').length).toBe(0)
    expect(document.body.textContent).not.toContain('Readers')
  })

  test('test_remove_secret_asks_before_deleting', async () => {
    let configured = true
    stubApi({
      'GET /api/secrets': () => ({ body: configured ? SECRETS : { secrets: [SECRETS.secrets[1]] } }),
      'DELETE /api/secrets/HF_TOKEN': () => {
        configured = false
        return { status: 204 }
      },
    })
    const m = mount(<Secrets />)
    await settle()
    await m.click('#se-hugging-face-token button:last-of-type')
    await settle()
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await clickIn('.u-modal .u-btn-danger')
    await settle()
    expect(calls.some((c) => c.method === 'DELETE' && c.path === '/api/secrets/HF_TOKEN')).toBe(true)
    expect(m.q('#se-hugging-face-token .se-row-control > span').textContent).toBe('Not set')
  })

  test('test_protected_secret_cannot_be_removed', async () => {
    stubApi({ 'GET /api/secrets': { body: { secrets: [SECRETS.secrets[1]] } } })
    const m = mount(<Secrets />)
    await settle()
    expect(m.all('[aria-label="Remove"]').length).toBe(0)
  })
})

describe('health', () => {
  test('test_service_stopped_on_demand_is_idle_not_failed', async () => {
    stubApi({
      'GET /api/services/health': {
        body: { services: [{ id: 'comfyui', name: 'ComfyUI', up: false, state: 'stopped', detail: '', url: null, stat: null }] },
      },
      'GET /api/services': { body: SERVICES },
    })
    const m = mount(<Health />)
    await settle()
    expect(m.all('.u-mark-err').length).toBe(0)
    expect(m.all('.u-mark-idle').length).toBeGreaterThan(0)
  })

  test('test_health_run_updates_marks', async () => {
    let up = false
    stubApi({
      'GET /api/services/health': () => ({
        body: { services: [{ id: 'memory', name: 'Memory', up, detail: '', url: null, stat: null }] },
      }),
      'GET /api/services': { body: SERVICES },
    })
    const m = mount(<Health />)
    await settle()
    expect(m.all('.u-mark-err').length).toBeGreaterThan(0)
    up = true
    await m.click('#se-run .u-btn')
    await settle()
    expect(m.all('.u-mark-err').length).toBe(0)
  })

  test('test_fix_failure_keeps_the_problem_and_reports', async () => {
    stubApi({
      'GET /api/services/health': { body: HEALTH_DOWN },
      'GET /api/services': { body: SERVICES },
      'POST /api/install/services/hal0-slots.service/repair': {
        status: 500,
        body: { error: { code: 'install.repair_failed', message: 'The restart did not finish' } },
      },
    })
    const m = mount(<Health />)
    await settle()
    // A check with no unit has no fix action.
    expect(m.all('.se-hrow .acts .u-iconbtn').length).toBe(1)
    await m.click('.se-hrow .acts .u-iconbtn')
    await settle()
    expect(m.text()).toContain('The restart did not finish')
    expect(m.text()).toContain('One image failed to pull')
    expect(m.all('.se-hrow .acts .u-iconbtn').length).toBe(1)
  })
})

test.each(['save', 'replace', 'failure', 'echo'])('Hugging Face token %s clears the input and keeps only server status', async (mode) => {
  const saved = SECRETS.secrets[0]
  let configured = mode === 'replace'
  let validRequest = false
  const token = crypto.randomUUID()
  const message = 'Could not write the secret'
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path === '/api/secrets' && !init?.method) {
      return json({ secrets: configured ? [saved] : [] })
    }
    if (path === '/api/secrets/HF_TOKEN' && init?.method === 'PUT') {
      validRequest = init.body === JSON.stringify({ value: token })
        && init.redirect === 'error' && !JSON.stringify(init.headers).includes(token)
      if (mode === 'failure' || mode === 'echo') {
        return json({ error: { message: mode === 'echo' ? token : message } }, 400)
      }
      configured = true
      return new Response(null, { status: 204 })
    }
    return json({}, 404)
  })
  const m = mount(<Secrets />)
  await settle()
  const row = '#se-hugging-face-token'
  expect(m.q(row).textContent).toContain(configured ? saved.masked : 'Not set')
  await m.click(`${row} button:first-of-type`)
  const selector = '.u-modal input[type="password"]'
  const field = document.querySelector<HTMLInputElement>(selector)!
  expect(field.autocomplete).toBe('off')
  await typeIn(selector, token)
  expect(document.body.innerHTML.includes(token)).toBe(false)
  await clickIn('.u-modal .u-btn-primary')
  expect(field.value === '').toBe(true)
  await settle()
  expect(validRequest).toBe(true)
  expect(document.body.innerHTML.includes(token)).toBe(false)
  if (mode === 'failure' || mode === 'echo') {
    expect(field.value === '').toBe(true)
    expect(document.body.textContent).toContain(mode === 'echo' ? 'That did not work.' : message)
  } else {
    expect(m.q(`${row} .se-row-control > span`).textContent).toBe(saved.masked)
  }
  m.unmount()
})

test('failed clear keeps the server mask and shows the route error', async () => {
  stubApi({
    'GET /api/secrets': { body: SECRETS },
    'DELETE /api/secrets/HF_TOKEN': { status: 400, body: { error: { message: 'Could not clear token' } } },
  })
  const m = mount(<Secrets />)
  await settle()
  await m.click('#se-hugging-face-token button:last-of-type')
  expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
  await clickIn('.u-modal .u-btn-danger')
  await settle()
  expect(document.body.textContent).toContain('Could not clear token')
  expect(m.q('#se-hugging-face-token .se-row-control > span').textContent).toBe(SECRETS.secrets[0].masked)
  m.unmount()
})
