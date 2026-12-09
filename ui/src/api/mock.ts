// hal0 dashboard: forced-mock switch. `VITE_MOCK_HAL0=1` (dev, e2e) serves every 2.0 route from
// ui/src/mocks/v2; anything else, and every build without the flag, reaches the network.
import { mockState, resolveMock, type MockState } from '../mocks/v2/handlers'

const FORCED = !!(import.meta.env && (import.meta.env as Record<string, unknown>).VITE_MOCK_HAL0 === '1')

// Playwright sets this flag so its own page.route handlers answer instead (same handlers, but failures can be injected).
const routedByTest = () => (globalThis as { __HAL0_ROUTED_MOCK__?: boolean }).__HAL0_ROUTED_MOCK__ === true

export function isMockForced(): boolean {
  return FORCED && !routedByTest()
}

let state: MockState | null = null

function parsePath(url: string | URL | Request): string | null {
  const raw = typeof url === 'string' ? url : url instanceof URL ? url.href : url.url
  if (raw.startsWith('/')) return raw
  try {
    const u = new URL(raw)
    return u.origin === globalThis.location?.origin ? u.pathname + u.search : null
  } catch {
    return null
  }
}

/** Drop-in `fetch`. Forced mock answers the routes the 2.0 contract names; page.route in e2e stays authoritative. */
export async function mockFetch(url: string | URL | Request, options?: RequestInit): Promise<Response> {
  const path = parsePath(url)
  if (isMockForced() && path) {
    const method = String(options?.method ?? (url instanceof Request ? url.method : 'GET'))
    let body: unknown = null
    if (typeof options?.body === 'string') {
      try {
        body = JSON.parse(options.body)
      } catch {
        body = options.body
      }
    }
    state ??= mockState()
    const hit = resolveMock(method, path, body, state)
    if (hit) {
      return new Response(hit.status === 204 ? null : JSON.stringify(hit.body), { status: hit.status, headers: { 'Content-Type': 'application/json' } })
    }
  }
  return fetch(url as RequestInfo, options)
}
