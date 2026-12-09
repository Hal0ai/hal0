import { IMAGE_STATUS } from '../../../mocks/v2/image'

export type Call = { method: string; path: string }

/** A fetch stub for the Image routes. `fail` names "METHOD path" requests that answer 500. */
export function stubImage(over: Record<string, unknown> = {}, fail: string[] = [], calls: Call[] = []): () => void {
  const original = globalThis.fetch
  const routes: Record<string, unknown> = {
    'GET /api/comfyui/status': IMAGE_STATUS,
    'GET /api/comfyui/logs': { lines: ['ComfyUI ready'] },
    'POST /api/comfyui/render/cancel': { status: 'cancel_requested' },
    'POST /api/comfyui/restart': { status: 'restart_requested' },
    ...over,
  }
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
    const path = raw.split('?')[0]
    const method = (init?.method ?? (input as Request).method ?? 'GET').toUpperCase()
    calls.push({ method, path })
    const key = `${method} ${path}`
    const headers = { 'Content-Type': 'application/json' }
    if (fail.includes(key)) return new Response(JSON.stringify({ error: { code: 'boom', message: 'Failed' } }), { status: 500, headers })
    const body = routes[key]
    if (body === undefined) return new Response(JSON.stringify({ error: { code: 'not_found', message: 'Not found' } }), { status: 404, headers })
    return new Response(JSON.stringify(body), { status: 200, headers })
  }) as typeof globalThis.fetch
  return () => {
    globalThis.fetch = original
  }
}
