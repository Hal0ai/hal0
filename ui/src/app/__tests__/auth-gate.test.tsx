// @vitest-environment happy-dom
// A session that ends mid-task must not take a half-filled form with it.
import { act } from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { mount } from '../../test/mount'
import { useAuthChallengeStore } from '../../stores/useAuthChallengeStore'
import { AuthGate } from '../AuthGate'

const SIGNED_OUT = { auth_required: false, admin_sign_in_required: true, tier: 'open' }
const app = <AuthGate><input data-testid="draft" /></AuthGate>

afterEach(() => {
  vi.unstubAllGlobals()
  useAuthChallengeStore.setState({ open: false, pending: null })
  document.body.innerHTML = ''
})

const serve = () => vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(SIGNED_OUT), { status: 200, headers: { 'content-type': 'application/json' } })))

test('the app stays mounted while the sign-in dialog is open', async () => {
  serve()
  useAuthChallengeStore.setState({ open: true, pending: null })
  const m = mount(app, { queryData: [[['auth-status'], SIGNED_OUT]] })
  expect(m.all('[data-testid="draft"]')).toHaveLength(1)
  expect(m.all('[data-testid="sign-in"]')).toHaveLength(0)
  await act(async () => useAuthChallengeStore.getState().dismiss())
  expect(m.all('[data-testid="sign-in"]')).toHaveLength(1)
  m.unmount()
})

test('a signed-out visitor still gets the sign-in page first', () => {
  serve()
  const m = mount(app, { queryData: [[['auth-status'], SIGNED_OUT]] })
  expect(m.all('[data-testid="sign-in"]')).toHaveLength(1)
  expect(m.all('[data-testid="draft"]')).toHaveLength(0)
  m.unmount()
})
