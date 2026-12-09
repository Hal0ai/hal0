import { IMAGE_LIST, IMAGE_MODELS, IMAGE_STATUS } from '../../../mocks/v2/image'

export type Call = { method: string; path: string }

/** A fetch stub for the Image routes. `fail` names "METHOD path" requests that answer 500. */
export function stubImage(over: Record<string, unknown> = {}, fail: string[] = [], calls: Call[] = []): () => void {
  const original = globalThis.fetch
  const routes: Record<string, unknown> = {
    'GET /api/comfyui/status': IMAGE_STATUS,
    'GET /api/comfyui/models': IMAGE_MODELS,
    'GET /api/comfyui/files': { root: '/m', files: [{ subdir: 'loras', relpath: 'x.safetensors', size_gb: 1.2 }] },
    'POST /api/comfyui/models/sdxl/install': { job: {} },
    'POST /api/comfyui/jobs/sdxl/cancel': { job: {} },
    'DELETE /api/comfyui/models/flux-schnell': { removed: [] },
    'DELETE /api/comfyui/files/loras/x.safetensors': { deleted: 'loras/x.safetensors' },
    'GET /api/comfyui/models/flux-schnell/fit': { fit: IMAGE_MODELS.models[0].fit, size: '1024x1024' },
    'POST /v1/images/generations': { data: [{ url: '/api/images/cache/a.png' }] },
    'GET /api/images': IMAGE_LIST,
    'DELETE /api/images/a1': {},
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
