// Display formatting shared by every area. Never returns NaN, undefined or an empty string for bad input.

// Engines are runner families, devices are runner keys or hardware names.
// Verified against src/hal0/runners/__init__.py (runtime_family and key fields).
const ENGINES: Record<string, string> = {
  'llama-server': 'llama.cpp',
  flm: 'FastFlowLM',
  halogen: 'halogen',
  kokoro: 'Kokoro',
  moonshine: 'Moonshine',
  comfyui: 'ComfyUI',
  qwen3tts: 'Qwen3-TTS',
}
const DEVICES: Record<string, string> = {
  vulkan: 'Vulkan',
  rocm: 'ROCm',
  cuda: 'CUDA',
  cpu: 'CPU',
  npu: 'NPU',
  xdna: 'NPU',
  standard: 'GPU',
  gpu: 'GPU',
}

/** "llama.cpp · Vulkan": engine and device, a middle dot, never a colon. */
export function backendLabel(engine: string, device: string): string {
  const e = ENGINES[engine] ?? engine
  const d = DEVICES[device.toLowerCase()] ?? device
  return [e, d].filter(Boolean).join(' · ')
}

const finite = (n: number | null | undefined): n is number => typeof n === 'number' && Number.isFinite(n)

const DASH = '–'

/** 95 -> "1m 35s". Bad input gives a dash. */
export function duration(seconds: number): string {
  if (!finite(seconds) || seconds < 0) return DASH
  const s = Math.round(seconds)
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${s % 60}s`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}h ${m % 60}m`
  return `${Math.floor(h / 24)}d ${h % 24}h`
}

/** "3m ago". Missing or unparsable input gives a dash. */
export function relTime(iso: string, now: Date): string {
  const t = Date.parse(iso)
  if (!finite(t)) return DASH
  const secs = Math.max(0, (now.getTime() - t) / 1000)
  if (secs < 45) return 'now'
  const m = Math.round(secs / 60)
  if (m < 60) return `${m}m ago`
  const h = Math.round(m / 60)
  if (h < 24) return `${h}h ago`
  return `${Math.round(h / 24)}d ago`
}

export function bytes(n: number): string {
  if (!finite(n) || n < 0) return DASH
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = n
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${i === 0 ? v : v.toFixed(v < 10 ? 1 : 0)} ${units[i]}`
}

export function count(n: number): string {
  if (!finite(n)) return DASH
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 10_000) return `${Math.round(n / 1000)}k`
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`
  return String(Math.round(n))
}
