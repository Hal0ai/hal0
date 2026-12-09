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
  util: 3,
  temp: 41,
  clock: 800,
}

export const handlers: MockHandler[] = [
  { method: 'GET', path: /^\/api\/comfyui\/status$/, reply: () => json(IMAGE_STATUS) },
  { method: 'GET', path: /^\/api\/comfyui\/logs$/, reply: () => json({ lines: ['ComfyUI ready', 'Loaded checkpoint'] }) },
  { method: 'POST', path: /^\/api\/comfyui\/render\/cancel$/, reply: () => json({ status: 'cancel_requested' }, 202) },
  { method: 'POST', path: /^\/api\/comfyui\/restart$/, reply: () => json({ status: 'restart_requested' }, 202) },
]
