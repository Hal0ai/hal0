// Mock routes for the Image area. Shapes follow src/hal0/api/routes/comfyui.py.
import type { MockHandler } from './handlers'

const json = (body: unknown, status = 200) => ({ status, body })

export const IMAGE_STATUS = {
  mode: 'inference',
  reachable: true,
  engine: 'running',
  container: { name: 'hal0-img', state: 'running' },
  endpoint: ':8188',
  queue: { running: 0, pending: 0 },
  progress: null,
  arbiter: { mode: 'llm', pinned: false, saved_llm_slots: [], switching: false, image_jobs: 0, phase: null },
  gate: { state: 'current', version_seen: '1' },
  util: 3,
  temp: 41,
  clock: 800,
}

export const IMAGE_MODELS = {
  models: [
    { id: 'flux-schnell', label: 'FLUX.1 schnell', task: 'txt2img', api_renderable: true, recommended: true, approx_gb: 22, missing_gb: 0, state: 'complete', sizes: ['1024x1024'], job: null, fit: { verdict: 'fits', reason: null, render_free_gb: 60, ram_free_gb: 40 } },
    { id: 'sdxl', label: 'SDXL base', task: 'txt2img', api_renderable: true, recommended: false, approx_gb: 6.5, missing_gb: 6.5, state: 'none', sizes: ['1024x1024'], job: null, fit: { verdict: 'fits', reason: null, render_free_gb: 60, ram_free_gb: 40 } },
    { id: 'big', label: 'Big model', task: 'txt2img', api_renderable: true, recommended: false, approx_gb: 90, missing_gb: 90, state: 'none', sizes: ['1024x1024'], job: null, fit: { verdict: 'wont_fit', reason: 'Needs more GPU memory than a render can have.', render_free_gb: 60, ram_free_gb: 40 } },
    { id: 'qedit', label: 'Qwen image edit', task: 'img2img', api_renderable: false, recommended: false, approx_gb: 20, missing_gb: 0, state: 'complete', sizes: [], job: null, fit: null },
    { id: 'wan', label: 'Wan video', task: 'txt2video', api_renderable: false, recommended: false, approx_gb: 30, missing_gb: 30, state: 'none', sizes: [], job: null, fit: null },
  ],
  store: { free_gb: 410.2, path: '/models/comfyui' },
  engine: { available: true, reason: null },
}

const NOW = 1796800000
/** A flat tinted square, so the mock gallery loads no network image. */
const tile = (c: string) => `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" fill="${c}"/></svg>`)}`
export const IMAGE_LIST = {
  items: [
    { name: 'a1', prompt: 'a cat in a hat', model: 'flux-schnell', size: '1024x1024', seed: 7, steps: 4, created: NOW, agent: null, asker_kind: 'operator', bytes: 900000, url: tile('peru') },
    { name: 'a2', prompt: 'a red fox at dusk', model: 'sdxl', size: '1024x1024', seed: 9, steps: 20, created: NOW - 600, agent: 'scout', asker_kind: 'agent', bytes: 800000, url: tile('steelblue') },
    { name: 'a3', prompt: 'a lighthouse', model: 'flux-schnell', size: '768x768', seed: 3, steps: 4, created: NOW - 1200, agent: null, asker_kind: 'unknown', bytes: 700000, url: tile('seagreen') },
  ],
  total: 3,
  limit: 24,
  offset: 0,
}

export const handlers: MockHandler[] = [
  { method: 'GET', path: /^\/api\/comfyui\/status$/, reply: () => json(IMAGE_STATUS) },
  { method: 'GET', path: /^\/api\/comfyui\/models$/, reply: () => json(IMAGE_MODELS) },
  { method: 'GET', path: /^\/api\/comfyui\/files$/, reply: () => json({ root: '/models/comfyui', files: [{ subdir: 'loras', relpath: 'detail.safetensors', size_gb: 0.4 }] }) },
  { method: 'POST', path: /^\/api\/comfyui\/models\/[^/]+\/install$/, reply: () => json({ job: { job_id: 'j1', model_id: 'sdxl', state: 'queued', bytes_downloaded: 0, bytes_total: 0, error: null } }, 202) },
  { method: 'POST', path: /^\/api\/comfyui\/jobs\/[^/]+\/cancel$/, reply: () => json({ job: {} }, 202) },
  { method: 'DELETE', path: /^\/api\/comfyui\/models\/[^/]+$/, reply: () => json({ removed: [], kept: [], affected: [] }) },
  { method: 'DELETE', path: /^\/api\/comfyui\/files\/.+$/, reply: () => json({ deleted: 'x' }) },
  { method: 'GET', path: /^\/api\/comfyui\/models\/[^/]+\/fit$/, reply: () => json({ fit: IMAGE_MODELS.models[0].fit, size: '1024x1024' }) },
  { method: 'POST', path: /^\/v1\/images\/generations$/, reply: () => json({ created: 1, data: [{ url: '/api/images/cache/mock.png' }] }) },
  {
    method: 'GET',
    path: /^\/api\/images$/,
    reply: (req) => {
      const q = req.url.searchParams
      const items = IMAGE_LIST.items.filter((i) => (!q.get('model') || i.model === q.get('model')) && (!q.get('agent') || i.agent === q.get('agent')))
      return json({ ...IMAGE_LIST, items, total: items.length })
    },
  },
  { method: 'DELETE', path: /^\/api\/images\/[^/]+$/, reply: () => ({ status: 204, body: null }) },
  { method: 'GET', path: /^\/api\/comfyui\/logs$/, reply: () => json({ lines: ['ComfyUI ready', 'Loaded checkpoint'] }) },
  { method: 'POST', path: /^\/api\/comfyui\/render\/cancel$/, reply: () => json({ status: 'cancel_requested' }, 202) },
  { method: 'POST', path: /^\/api\/comfyui\/restart$/, reply: () => json({ status: 'restart_requested' }, 202) },
]
