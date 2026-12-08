/**
 * v2Mock: the Playwright `test` every 2.0 spec imports. It serves the 2.0 routes from ui/src/mocks/v2
 * (the same handlers the forced-mock dev server uses) and fails a test on any console error or warning,
 * page error, or request that leaves the dev server's origin.
 */
import { test as base, expect, type Page } from '@playwright/test'
import { mockState, resolveMock, type MockState, type MockVariant } from '../../../src/mocks/v2/handlers'
import { SESSION_PREFS_SEED } from '../../../src/mocks/v2/fixtures'
import type { RunEvent } from '../../../src/api/v2/types'
import { emitSseTyped, installSseHarness } from './sseHarness'

const OPEN_STATUS = { auth_required: false, has_admin_key: false, lan_exposed: false, admin_gated: false, admin_sign_in_required: false, tier: 'admin' }

const expected = new WeakMap<Page, string[]>()

/** Serve every 2.0 route from the mock state; the auth probe answers "signed in". */
export async function installV2Mocks(page: Page, state: MockState, variant: MockVariant = 'default'): Promise<void> {
  state.variant = variant
  await page.addInitScript(() => {
    ;(globalThis as { __HAL0_ROUTED_MOCK__?: boolean }).__HAL0_ROUTED_MOCK__ = true
  })
  // The conversation list keeps pins on the browser, so the sample pins go there before the page loads.
  await page.addInitScript((seed) => {
    if (!globalThis.localStorage.getItem('hal0.chat.sessionPrefs')) globalThis.localStorage.setItem('hal0.chat.sessionPrefs', JSON.stringify(seed))
  }, SESSION_PREFS_SEED)
  await installSseHarness(page)
  await page.route((u) => u.pathname.startsWith('/api/'), async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.pathname === '/api/auth/status') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(OPEN_STATUS) })
    }
    let body: unknown = null
    const raw = req.postData()
    if (raw) {
      try {
        body = JSON.parse(raw)
      } catch {
        body = raw
      }
    }
    const hit = resolveMock(req.method(), url.pathname + url.search, body, state)
    if (!hit) return route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ error: { code: 'not_found', message: 'Not found' } }) })
    return route.fulfill({ status: hit.status, contentType: 'application/json', body: JSON.stringify(hit.body) })
  })
}

/** Make one route answer with `status`. The browser's own "Failed to load resource" line is then expected. */
export async function failRoute(page: Page, method: string, path: RegExp, status: number): Promise<void> {
  expected.set(page, [...(expected.get(page) ?? []), 'Failed to load resource'])
  await page.route(path, (route) => {
    if (route.request().method() !== method) return route.fallback()
    return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify({ error: { code: 'failed', message: 'Failed' } }) })
  })
}

/** Push run events to the page's open event stream for `runId`. */
export async function emitRunEvents(page: Page, runId: string, events: RunEvent[]): Promise<void> {
  for (const ev of events) await emitSseTyped(page, `/api/runs/${runId}/events`, ev.type, ev)
}

export const test = base.extend<{ mock: MockState; _guard: void }>({
  mock: async ({}, use) => {
    await use(mockState())
  },
  _guard: [
    async ({ page, mock, baseURL }, use) => {
      const problems: string[] = []
      page.on('console', (m) => {
        if (m.type() !== 'error' && m.type() !== 'warning') return
        const t = m.text()
        if ((expected.get(page) ?? []).some((e) => t.includes(e))) return
        problems.push(`console ${m.type()}: ${t}`)
      })
      page.on('pageerror', (e) => problems.push(`page error: ${e.message}`))
      page.on('request', (r) => {
        const u = new URL(r.url())
        if (baseURL && !r.url().startsWith('data:') && u.origin !== new URL(baseURL).origin) problems.push(`off-origin request: ${r.url()}`)
      })
      await installV2Mocks(page, mock)
      await use()
      expect(problems).toEqual([])
    },
    { auto: true },
  ],
})

export { expect }
