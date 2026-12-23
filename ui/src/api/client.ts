// hal0 v3 dashboard — fetch wrapper + structured error envelope (Phase B1).
//
// Ported from `ui-vue.bak/src/composables/useApi.js`. Same contract:
//   - 2xx returns parsed JSON (or `null` on 204).
//   - non-2xx throws `Hal0Error` with the backend's `{error: {code,message,details}}`
//     envelope lifted out so callers can branch on `err.code`.
//
// The dev server proxies `/api` and `/v1` to the local hal0-api (8080).
// Production deploy lives behind Traefik on the same origin.

import { mockFetch } from './mock'

/**
 * Hal0Error — thrown on non-2xx responses. Carries the structured envelope
 * the backend defines in `hal0.api.middleware.error_codes`. `status` mirrors
 * the HTTP status; `code` defaults to `'system.unknown'` when the body
 * isn't a parseable envelope.
 */
export class Hal0Error extends Error {
  code: string
  status: number
  details: Record<string, unknown>

  constructor(
    message: string,
    init: { code?: string; status?: number; details?: Record<string, unknown> | null } = {},
  ) {
    super(message)
    this.name = 'Hal0Error'
    this.code = init.code ?? 'system.unknown'
    this.status = init.status ?? 0
    this.details = init.details ?? {}
  }
}

/**
 * Lift the backend's `{error:{code,message,details}}` envelope off a
 * non-2xx `Response` into a `Hal0Error`, tolerating a non-JSON or
 * FastAPI-default `{detail}` body. Shared by `api()` and by callers that
 * bypass it for raw fetches (e.g. the board-chat SSE POST in useBoard.ts,
 * which can't route through `api()` because a 2xx response is a stream,
 * not JSON).
 */
export async function readErrorEnvelope(res: Response): Promise<Hal0Error> {
  let message = `API error ${res.status}`
  let code = 'system.unknown'
  let details: Record<string, unknown> | null = null
  try {
    const parsed = await res.json()
    const env = parsed?.error
    if (env && typeof env === 'object') {
      message = env.message || message
      code = env.code || code
      details = env.details || null
    } else if (parsed?.detail) {
      message = parsed.detail
    }
  } catch {
    // body wasn't parseable — keep generic message
  }
  return new Hal0Error(message, { code, status: res.status, details })
}

export interface ApiOptions extends Omit<RequestInit, 'body'> {
  /** Pre-serialised JSON or a plain object that we stringify for you. */
  body?: BodyInit | Record<string, unknown> | null
  /**
   * Skip the mockFetch fallback layer and call window.fetch directly.
   * Used by SSE attachments + raw download helpers.
   */
  raw?: boolean
  /**
   * Called with the raw `Response` before the body is read, for a caller that needs a header the
   * parsed JSON does not carry (the arbiter hook reads `Date`). Not called when the request
   * itself fails.
   */
  onResponse?: (res: Response) => void
}

function serialiseBody(body: ApiOptions['body']): BodyInit | undefined {
  if (body == null) return undefined
  if (typeof body === 'string') return body
  if (body instanceof FormData || body instanceof Blob || body instanceof URLSearchParams) {
    return body
  }
  if (body instanceof ArrayBuffer || ArrayBuffer.isView(body)) return body as BodyInit
  return JSON.stringify(body)
}

/**
 * Low-level fetch wrapper. Throws Hal0Error on non-2xx; returns parsed JSON
 * (or null for 204) otherwise. Use through the per-resource hooks; this is
 * exported for the SSE / WS helpers and for tests.
 */
export async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
  const { raw, body, headers, onResponse, ...rest } = options
  const fetcher = raw ? fetch : mockFetch
  const init: RequestInit = {
    ...rest,
    body: serialiseBody(body),
    headers: {
      Accept: 'application/json',
      ...(body && !(body instanceof FormData) ? { 'Content-Type': 'application/json' } : {}),
      ...headers,
    },
  }
  const res = await fetcher(path, init)
  onResponse?.(res)

  if (!res.ok) {
    throw await readErrorEnvelope(res)
  }

  if (res.status === 204) return null as T
  // Some endpoints return an empty body with 200 — guard the .json() call.
  const text = await res.text()
  if (!text) return null as T
  try {
    return JSON.parse(text) as T
  } catch {
    return text as unknown as T
  }
}

/** POST `body` and hand the answer to the browser as a file, named by the server or `fallbackName`. */
export async function downloadFile(
  path: string,
  body: Record<string, unknown>,
  fallbackName: string,
): Promise<void> {
  const res = await mockFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw await readErrorEnvelope(res)
  const named = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') ?? '')
  const url = URL.createObjectURL(await res.blob())
  const a = document.createElement('a')
  a.href = url
  a.download = named?.[1] ?? fallbackName
  a.click()
  URL.revokeObjectURL(url)
}

/** Convenience: typed GET. */
export const apiGet = <T = unknown>(path: string) => api<T>(path)

/** Convenience: typed POST with optional JSON body. */
export const apiPost = <T = unknown>(path: string, body?: ApiOptions['body']) =>
  api<T>(path, { method: 'POST', body })

/** Convenience: typed PATCH with JSON body. */
export const apiPatch = <T = unknown>(path: string, body?: ApiOptions['body']) =>
  api<T>(path, { method: 'PATCH', body })

/** Convenience: typed PUT with JSON body. */
export const apiPut = <T = unknown>(path: string, body?: ApiOptions['body']) =>
  api<T>(path, { method: 'PUT', body })

/** Convenience: typed DELETE. */
export const apiDelete = <T = unknown>(path: string) =>
  api<T>(path, { method: 'DELETE' })

/** Shown when a pull-progress reconcile GET comes back 401 (#2824). */
export const SIGNED_OUT_MESSAGE =
  'Signed out — sign in again to see progress. The pull keeps running on the server.'

/** True when `e` is the 401 a lapsed or revoked session produces. */
export function isSignedOut(e: unknown): boolean {
  return e instanceof Hal0Error && e.status === 401
}
