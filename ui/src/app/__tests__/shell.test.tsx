// @vitest-environment happy-dom
import { act, type ComponentType } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { useAuthChallengeStore } from '../../stores/useAuthChallengeStore'
import { AuthGate } from '../AuthGate'
import { AREAS } from '../areas'
import { Shell } from '../Shell'
import { COPY } from '../copy'

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => new Response('[]', { status: 200 })))
})

afterEach(() => {
  window.location.hash = ''
  vi.unstubAllGlobals()
  useAuthChallengeStore.setState({ open: false })
})

describe('shell', () => {
  test('test_rail_has_seven_areas_in_order', () => {
    const m = mount(<Shell />)
    expect(m.all('.app-rail-btn').map((b) => b.textContent)).toEqual(['Chat', 'Agents', 'Slots', 'Image', 'Memory', 'Board', 'Activity', 'Settings'])
    expect(AREAS.map((a) => a.id)).toEqual(['chat', 'agents', 'slots', 'image', 'memory', 'board', 'activity', 'settings'])
    m.unmount()
  })
  test('test_chat_is_home', () => {
    const m = mount(<Shell />)
    expect(m.q('[aria-current=page]').textContent).toBe('Chat')
    m.unmount()
  })
  test('test_click_sets_hash_and_aria_current', async () => {
    const m = mount(<Shell />)
    await act(async () => {
      m.all('.app-rail-btn')[4].click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(window.location.hash).toBe('#memory')
    expect(m.q('[aria-current=page]').textContent).toBe('Memory')
    m.unmount()
  })
  test('test_area_error_shows_unavailable_and_rail_still_works', async () => {
    const original = AREAS[0].View
    const Boom: ComponentType = () => {
      throw new Error('boom')
    }
    ;(AREAS as unknown as { View: unknown }[])[0] = { ...AREAS[0], View: Boom }
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const m = mount(<Shell />)
    expect(m.text()).toContain(String(COPY.text.areaFailed))
    await act(async () => {
      m.all('.app-rail-btn')[1].click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(m.q('[aria-current=page]').textContent).toBe('Agents')
    expect(m.text()).not.toContain(String(COPY.text.areaFailed))
    spy.mockRestore()
    ;(AREAS as unknown as { View: unknown }[])[0] = { ...AREAS[0], View: original }
    m.unmount()
  })
  test('test_signed_out_shows_gate_not_shell', () => {
    const status = { auth_required: true, has_admin_key: true, lan_exposed: false, admin_gated: true, admin_sign_in_required: true, tier: 'open' }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(status), { status: 200 })))
    const m = mount(<AuthGate><Shell /></AuthGate>, { queryData: [[['auth-status'], status]] })
    expect(m.all('[data-testid=sign-in]')).toHaveLength(1)
    expect(m.all('.app-rail')).toHaveLength(0)
    const input = m.q('[data-testid=sign-in] input') as HTMLInputElement
    expect(input.type).toBe('password')
    expect(input.autocomplete).toBe('current-password')
    expect(input.placeholder).toBe('sign-in key')
    m.unmount()
  })
  test('test_refused_action_asks_in_a_modal_over_the_app_and_retries_once', async () => {
    const status = { auth_required: false, has_admin_key: true, lan_exposed: true, admin_gated: true, admin_sign_in_required: false, tier: 'anon' }
    const fetch = vi.fn(async (path: string) => (path === '/api/auth/status' ? Response.json(status) : Response.json([])))
    vi.stubGlobal('fetch', fetch)
    const execute = vi.fn().mockResolvedValue(undefined)
    const m = mount(<AuthGate><Shell /></AuthGate>, { queryData: [[['auth-status'], status]] })
    act(() => useAuthChallengeStore.getState().request({ execute } as never, { id: 1 }))
    expect(m.all('.app-rail')).toHaveLength(1)
    expect(m.all('[data-testid=sign-in]')).toHaveLength(0)
    const input = document.querySelector('[data-testid=sign-in-challenge] input') as HTMLInputElement
    expect(input.type).toBe('password')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'k')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const go = [...document.querySelectorAll('button')].find((b) => b.textContent === String(COPY.action.signInRetry)) as HTMLButtonElement
    await act(async () => go.click())
    await vi.waitFor(() => expect(execute).toHaveBeenCalledTimes(1))
    expect(execute).toHaveBeenCalledWith({ id: 1 })
    expect(m.all('.app-rail')).toHaveLength(1)
    m.unmount()
  })
  test('test_closing_the_challenge_keeps_the_app_and_does_not_retry', async () => {
    const execute = vi.fn()
    const m = mount(<AuthGate><Shell /></AuthGate>)
    act(() => useAuthChallengeStore.getState().request({ execute } as never, {}))
    const close = [...document.querySelectorAll('button')].find((b) => b.textContent === String(COPY.action.close)) as HTMLButtonElement
    await act(async () => close.click())
    expect(useAuthChallengeStore.getState().open).toBe(false)
    expect(execute).not.toHaveBeenCalled()
    expect(m.all('.app-rail')).toHaveLength(1)
    m.unmount()
  })
})

test.each([true, false])('sign out handles route success=%s', async (success) => {
  const status = { auth_required: true, admin_sign_in_required: false, tier: 'admin' }
  let signedIn = true
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/api/auth/logout' && init?.method === 'POST') {
      if (!success) return new Response('{}', { status: 503 })
      signedIn = false
      return Response.json({ ok: true })
    }
    if (path === '/api/auth/status') {
      return Response.json(signedIn ? status : { ...status, tier: 'anon', admin_sign_in_required: true })
    }
    return Response.json([])
  })
  vi.stubGlobal('fetch', fetch)
  const m = mount(<AuthGate><Shell /></AuthGate>, { queryData: [[['auth-status'], status]] })
  expect(m.q('.app-topbar').textContent).toContain('Admin')
  await act(async () => {
    m.all('.app-topbar button').at(-1)?.click()
  })
  await vi.waitFor(async () => {
    await act(async () => {})
    if (success) expect(m.all('[data-testid=sign-in]')).toHaveLength(1)
    else expect(m.text()).toContain('Could not sign out. Try again.')
  })
  expect(fetch).toHaveBeenCalledWith('/api/auth/logout', expect.objectContaining({ method: 'POST' }))
  expect(m.all('.app-topbar')).toHaveLength(success ? 0 : 1)
  m.unmount()
})

describe('session chip', () => {
  test('test_browsing_without_a_session_offers_sign_in_that_opens_the_key_form', async () => {
    const status = { auth_required: false, has_admin_key: true, lan_exposed: true, admin_gated: true, admin_sign_in_required: false, tier: 'anon' }
    vi.stubGlobal('fetch', vi.fn(async (path: string) => (path === '/api/auth/status' ? Response.json(status) : Response.json([]))))
    const m = mount(<AuthGate><Shell /></AuthGate>, { queryData: [[['auth-status'], status]] })
    const btn = m.all('.app-topbar button').find((b) => b.textContent === String(COPY.action.signIn)) as HTMLButtonElement
    await act(async () => btn.click())
    expect(document.querySelectorAll('[data-testid=sign-in-challenge]')).toHaveLength(1)
    m.unmount()
  })
  test('test_no_key_set_shows_no_sign_in', () => {
    const status = { auth_required: false, has_admin_key: false, lan_exposed: false, admin_gated: false, admin_sign_in_required: false, tier: 'anon' }
    vi.stubGlobal('fetch', vi.fn(async (path: string) => (path === '/api/auth/status' ? Response.json(status) : Response.json([]))))
    const m = mount(<AuthGate><Shell /></AuthGate>, { queryData: [[['auth-status'], status]] })
    expect(m.all('.app-topbar button').some((b) => b.textContent === String(COPY.action.signIn))).toBe(false)
    m.unmount()
  })
})
