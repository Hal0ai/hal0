// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { SlotLimits, limitsProblem } from '../SlotLimits'

const calls: { url: string; method: string; body: unknown }[] = []

function stubFetch(put: { status: number; body: unknown }) {
  calls.length = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    calls.push({ url: String(url), method, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    const reply = method === 'PUT' ? put : { status: 200, body: { slots: { idle_timeout_s: 120, evict_pressure_mb: 4096, preload_evict_enabled: false, max_slots: 4, port_range_start: 8100, port_range_end: 8200 } } }
    return new Response(JSON.stringify(reply.body), { status: reply.status, headers: { 'content-type': 'application/json' } })
  }))
}

const q = (sel: string): HTMLElement => {
  const el = document.body.querySelector<HTMLElement>(sel)
  if (!el) throw new Error(`no element matches "${sel}"`)
  return el
}
const button = (label: string): HTMLButtonElement => {
  const b = [...document.body.querySelectorAll('button')].find((x) => (x.textContent ?? '').trim() === label)
  if (!b) throw new Error(`no button "${label}"`)
  return b as HTMLButtonElement
}
async function settle() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 20))
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('slot limits', () => {
  test('checks the numbers before saving', () => {
    const ok = { idle: '300', pressure: '8192', evict: true, max: '0', start: '8100', end: '8200' }
    expect(limitsProblem(ok)).toBeNull()
    expect(limitsProblem({ ...ok, idle: 'x' })).toMatch(/whole/i)
    expect(limitsProblem({ ...ok, start: '80' })).toMatch(/1024/)
    expect(limitsProblem({ ...ok, start: '9000' })).toMatch(/last port/i)
  })

  test('opens with the saved values and saves the changed ones', async () => {
    stubFetch({ status: 200, body: {} })
    mount(<SlotLimits />)
    await act(async () => button('Slot limits').click())
    await settle()
    const idle = q('input[aria-label="Idle unload (s)"]') as HTMLInputElement
    expect(idle.value).toBe('120')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(idle, '60')
      idle.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => button('Save').click())
    await settle()
    const put = calls.find((c) => c.method === 'PUT')
    expect(put?.url).toBe('/api/settings')
    expect((put?.body as { slots: { idle_timeout_s: number; preload_evict_enabled: boolean } }).slots).toMatchObject({ idle_timeout_s: 60, preload_evict_enabled: false, max_slots: 4 })
  })

  test('shows the route error and keeps the window open', async () => {
    stubFetch({ status: 422, body: { error: { code: 'settings.invalid', message: 'slots.max_slots is too low' } } })
    mount(<SlotLimits />)
    await act(async () => button('Slot limits').click())
    await settle()
    await act(async () => button('Save').click())
    await settle()
    expect(document.body.textContent).toContain('too low')
    expect(document.body.querySelector('[role=dialog]')).not.toBeNull()
  })

  test('labels the switch, explains 0, and blocks a backwards port range', async () => {
    stubFetch({ status: 200, body: {} })
    mount(<SlotLimits />)
    await act(async () => button('Slot limits').click())
    await settle()
    expect(document.body.textContent).toContain('Unload to fit')
    expect(document.body.textContent).toContain('0 = no limit')
    const end = q('input[aria-label="Last port"]') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(end, '8000')
      end.dispatchEvent(new Event('input', { bubbles: true }))
    })
    expect(document.body.textContent).toContain('Last port must be at least the first')
    expect(button('Save').disabled).toBe(true)
  })
})
