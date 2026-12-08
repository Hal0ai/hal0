import type { MockHandler, MockState } from './handlers'

// Sample data for the Activity area. Fictional names and documentation addresses only.

const T = '2026-12-08T09:00:00Z'

interface Variant {
  slotNames: string[]
  longModel: string
  longTarget: string
  longAgent: string
}

const BASE: Variant = {
  slotNames: ['agent', 'code', 'fast', 'img', 'embed', 'stt'],
  longModel: 'qwen3-8b-instruct',
  longTarget: 'src/header.html',
  longAgent: 'hal0',
}

const LONG: Variant = {
  slotNames: ['agent', 'code', 'fast', 'img', 'embed', 'stt', 'scratch'],
  longModel: 'unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF-Q4_K_M-long-model-name',
  longTarget: 'services/deep/nested/path/inside/the/project/src/components/landing/Header.tsx',
  longAgent: 'a-very-long-agent-name-that-keeps-going',
}

const variant = (state: MockState): Variant => (state.variant === 'long' ? LONG : BASE)

const ok = (body: unknown) => ({ status: 200, body })

const slot = (
  name: string,
  type: string,
  state: string,
  extra: Record<string, unknown> = {},
): Record<string, unknown> => ({
  name,
  type,
  device: 'vulkan',
  model: 'qwen3-8b',
  model_id: 'qwen3-8b',
  state,
  metrics: { tokens_per_sec: 31.4, ttft: 420, ctx: 32768, kv: 0.21, mem: 6144 },
  spark: [18, 22, 19, 31, 27, 34, 29, 31],
  ctx_effective: 32768,
  ...extra,
})

const slotsOf = (v: Variant) => [
  slot('agent', 'llm', 'ready', { model_id: v.longModel, metrics: { tokens_per_sec: 31.4, ttft: 420, ctx: 32768, kv: 0.21, mem: 6144 } }),
  slot('code', 'llm', 'serving', { model_id: v.longModel, metrics: { tokens_per_sec: 22.1, ttft: 610, ctx: 65536, kv: 0.44, mem: 9216 } }),
  slot('fast', 'llm', 'idle', { model_id: v.longModel, metrics: { tokens_per_sec: 74.9, ttft: 120, ctx: 16384, kv: 0.08, mem: 3072 } }),
  slot('img', 'llm', 'offline', { model_id: v.longModel, metrics: {} }),
  slot('embed', 'embedding', 'ready', { model_id: 'embed-large-v2', metrics: { tokens_per_sec: 410, ctx: 8192 } }),
  slot('stt', 'transcription', 'offline', { model_id: 'whisper-large-v3-turbo', metrics: {} }),
  ...(v === LONG ? [slot('scratch', 'llm', 'ready', { model_id: v.longModel, metrics: { tokens_per_sec: 12.5, ctx: 8192 } })] : []),
]

const systemStats = (v: Variant) => ({
  ts: T,
  fleet: { gpu_util: 38, vram_bytes: 6_442_450_944, gtt_bytes: 1_073_741_824, power_w: 96, temp_c: 61 },
  slots: [
    { slot_id: 'agent', state: 'ready', vram_bytes: 6_442_450_944, inflight: 0, kv_used: 0.21, ts: T },
    { slot_id: 'code', state: 'serving', vram_bytes: 9_663_676_416, inflight: 2, kv_used: 0.44, ts: T },
    { slot_id: 'fast', state: 'idle', vram_bytes: 3_221_225_472, inflight: 0, kv_used: 0.08, ts: T },
  ],
})

const statsHardware = (v: Variant) => ({
  gpu_util: 0.38,
  cpu_util: 0.22,
  npu_util: null,
  gpu_temp_c: 61,
  memory: {
    ram: { limit_gb: 64, used_gb: 38.5, free_gb: 25.5, source: 'system' },
    gpu: {
      kind: 'shared',
      total_gb: 64,
      used_gb: 38.5,
      free_gb: 25.5,
      this_box: [{ slot: 'agent', gb: 6, state: 'ready' }],
      image_engine_gb: 0,
      image_engine_slot: null,
      image_engine_estimated: false,
      other_guests_gb: 0,
      attribution_excess_gb: 0,
    },
    render_free_gb: 25.5,
    render_ram_free_gb: 25.5,
  },
  per_slot: { agent: { vram_mb: 6144, state: 'ready' } },
})

const statsPower = () => ({ gpu_power_w: 96, gpu_temp_c: 61, gpu_sclk_mhz: 1180, cpu_temp_c: 58 })

const throughput = () => ({
  window_s: 100,
  bucket_s: 5,
  samples: Array.from({ length: 20 }, (_, i) => ({ ts: 1765179600 + i * 5, total_tps: 20 + (i % 5) * 6, serving_slots: i % 3 })),
  per_slot: {},
})

const USAGE_COUNT: Record<string, [number, number]> = { '1h': [60, 60], '24h': [48, 1800], '7d': [56, 10800], '30d': [60, 43200], '90d': [90, 86400] }
const statsUsage = (v: Variant, window: string) => {
  const [n, bucket_s] = USAGE_COUNT[window] ?? USAGE_COUNT['24h']
  const row = (key: string, k: number) => ({ key, requests: 400 * k, errors: 3 * k, tokens_in: 640_000 * k, tokens_out: 760_000 * k, tps_avg: 31, ttft_p50_ms: 420 })
  return {
    window,
    from: T,
    to: T,
    bucket_s,
    buckets: Array.from({ length: n }, (_, i) => ({ ts: new Date(Date.parse(T) - (n - i) * bucket_s * 1000).toISOString(), tokens: { agent: 20_000 + (i % 7) * 3000, code: 12_000 + (i % 5) * 2000, ...(v === LONG ? { scratch: 4000 } : {}) } })),
    totals: { requests: 898, errors: 6, tokens_in: 1_330_000, tokens_out: 1_300_000, tps_avg: 33, ttft_ms: { p50: 400, p95: 2600 }, queue_ms: { p50: 210, p95: 1130 } },
    by_slot: [row('agent', 1), row('code', 0.6)],
    by_model: [row(v.longModel, 1), row('embed-large-v2', 0.2)],
  }
}

const statsSummary = (v: Variant, window: string) => ({
  window: { from: T, to: T, bucket: window },
  totals: { requests: 846, ok: 830, errors: 16, tokens_completed: 1_284_512 },
  by_model: [
    {
      model_id: v.longModel,
      runner: 'llama-server',
      device: 'vulkan',
      modality: 'text',
      ttft_ms: { p50: 420, p95: 1900 },
      tps_decode: { avg: 31.4, p50: 30.2 },
      tps_prefill: { avg: 640 },
      spec_accept_rate: 0.15,
      ok: 620,
      errors: 12,
    },
    {
      model_id: 'embed-large-v2',
      runner: 'llama-server',
      device: 'vulkan',
      modality: 'embedding',
      ttft_ms: { p50: 90, p95: null },
      tps_decode: { avg: 410, p50: 402 },
      tps_prefill: { avg: 900 },
      spec_accept_rate: null,
      ok: 210,
      errors: 4,
    },
  ],
  buckets: Array.from({ length: 24 }, (_, i) => ({ ts: T, requests: 30 + (i % 7), tokens_completed: 40_000 + i * 900 })),
})

const statsActivity = (v: Variant) => ({
  window: '1h',
  window_s: 3600,
  bucket_s: 60,
  buckets: 60,
  end: T,
  fleet: { gpu_util: Array.from({ length: 60 }, (_, i) => (i % 4 === 0 ? null : (30 + (i % 9)) / 100)), npu_util: [] },
  slots: {
    agent: { tps: Array.from({ length: 60 }, (_, i) => 20 + (i % 7)), peak_tps: 41, tokens: 412_000, requests: 412, errors: 3, ttft_p50_ms: 420 },
    code: { tps: Array.from({ length: 60 }, (_, i) => 10 + (i % 5)), peak_tps: 31, tokens: 238_000, requests: 238, errors: 9, ttft_p50_ms: 610 },
    fast: { tps: Array.from({ length: 60 }, (_, i) => 40 + (i % 11)), peak_tps: 92, tokens: 190_000, requests: 190, errors: 1, ttft_p50_ms: 120 },
  },
})

const hardware = (v: Variant) => ({
  hostname: 'box.example',
  platform_label: 'Strix Halo',
  cpu_model: 'AMD Ryzen AI Max+ 395',
  cpu_cores: 16,
  cpu_threads: 32,
  ram_total_mb: 65_536,
  ram_available_mb: 26_112,
  disk_free_mb: v === LONG ? 148_000 : 612_000,
  disk_total_mb: 1_800_000,
  gpu_name: 'AMD Radeon Graphics',
  memory_kind: 'unified',
  unified_memory_mb: 65_536,
  npu_present: true,
  npu_name: 'Intel NPU',
})

const servicesHealth = () => ({
  services: [
    { id: 'hal0-api', name: 'hal0 api', up: true, state: 'up', detail: '', url: null, stat: null },
    { id: 'hermes', name: 'Hermes', up: true, state: 'up', detail: '', url: null, stat: null },
    { id: 'hindsight', name: 'Hindsight', up: true, state: 'up', detail: '', url: null, stat: null },
    { id: 'comfyui', name: 'ComfyUI', up: false, state: 'stopped', detail: '', url: null, stat: null },
  ],
})

interface ActivityRecord {
  id: number
  ts: string
  kind: string
  category: string
  action: string
  target: string | null
  actor: string
  severity: string
  outcome: string | null
  message: string
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  error: string | null
  duration_ms: number | null
  request_id: string | null
}

const activityRecords = (v: Variant): ActivityRecord[] => [
  {
    id: 1, ts: '2026-12-08T08:59:00Z', kind: 'action', category: 'slot', action: 'slot.edit_config', target: v.longTarget,
    actor: 'dashboard', severity: 'ok', outcome: 'ok', message: 'Slot fast came off the NPU',
    before: { state: 'loaded' }, after: { state: 'unloaded' }, error: null, duration_ms: 1900, request_id: 'req_1a2b3c4d',
  },
  {
    id: 2, ts: '2026-12-08T08:58:00Z', kind: 'action', category: 'approval', action: 'approval.approve', target: 'approval-7',
    actor: 'mcp:builder', severity: 'info', outcome: 'ok', message: 'builder asked to write a file and you said yes',
    before: { asked: 'write a file' }, after: { answered: 'allowed' }, error: null, duration_ms: 8200, request_id: 'req_9f8e7d6c',
  },
  {
    id: 3, ts: '2026-12-08T08:57:00Z', kind: 'action', category: 'merge', action: 'merge.smart', target: 'run-4f2a',
    actor: 'system', severity: 'info', outcome: 'ok', message: 'Merged automatically (smart)',
    before: { branch: 'run-4f2a' }, after: { branch: 'website' }, error: null, duration_ms: 5200, request_id: null,
  },
  {
    id: 4, ts: '2026-12-08T08:56:00Z', kind: 'event', category: 'slot', action: 'slot.load_failed', target: 'fast',
    actor: 'system', severity: 'error', outcome: 'error', message: 'Slot fast did not load',
    before: { state: 'unloaded' }, after: { state: 'failed' }, error: 'the NPU runtime did not start', duration_ms: 9400, request_id: null,
  },
  {
    id: 5, ts: '2026-12-08T08:55:00Z', kind: 'action', category: 'settings', action: 'settings.update', target: 'idle_unload',
    actor: 'dashboard', severity: 'info', outcome: 'ok', message: 'Changed the idle unload time for slot scratch',
    before: { idle_unload: '30 min' }, after: { idle_unload: '10 min' }, error: null, duration_ms: 90, request_id: null,
  },
  {
    id: 6, ts: '2026-12-08T08:54:00Z', kind: 'action', category: 'model', action: 'model.pull', target: 'flux1-dev',
    actor: 'mcp:scout', severity: 'warn', outcome: 'error', message: 'Model pull did not finish',
    before: { pulled: '11.2 GB' }, after: { pulled: '23.8 GB' }, error: 'connection reset', duration_ms: 412_000, request_id: 'req_11223344',
  },
  {
    id: 7, ts: '2026-12-08T08:53:00Z', kind: 'event', category: 'memory', action: 'memory.consolidation_finished', target: 'shared',
    actor: 'system', severity: 'info', outcome: 'ok', message: 'Memory consolidation finished',
    before: { waiting: 214 }, after: { waiting: 0 }, error: null, duration_ms: 386_000, request_id: null,
  },
  {
    id: 8, ts: '2026-12-08T08:52:00Z', kind: 'action', category: 'identity', action: 'agent.install_revoked', target: 'scout-old',
    actor: 'dashboard', severity: 'warn', outcome: 'ok', message: 'Revoked the key for scout-old',
    before: { key: 'active' }, after: { key: 'revoked' }, error: null, duration_ms: 60, request_id: null,
  },
]

/** A time `min` minutes before now, so a range filter keeps the sample lines. */
const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString()

const journalEntries = () => ({
  entries: [
    { id: 1, ts: ago(1), source: 'hal0', level: 'info', msg: 'Slot fast unloaded after the idle timeout' },
    { id: 2, ts: ago(2), source: 'slot:code', level: 'warn', msg: 'The NPU runtime did not start, exit 1' },
    { id: 3, ts: ago(3), source: 'hal0', level: 'error', msg: 'Request cancelled by the caller' },
    { id: 4, ts: ago(4), source: 'memory', level: 'info', msg: 'Consolidation finished, 214 memories waited' },
    { id: 5, ts: ago(5), source: 'hal0', level: 'info', msg: 'The plugin bundle is loaded' },
    { id: 6, ts: ago(6), source: 'slot:fast', level: 'warn', msg: 'Model file is incomplete, the pull stopped at 47%' },
  ],
  next_since: 6,
})

const GET = (path: RegExp, reply: (req: { url: URL; body: unknown }, state: MockState) => { status: number; body: unknown }) => ({
  method: 'GET',
  path,
  reply,
})

/** The routes the Activity area reads. The reply picks the long values when the mock state says so. */
export const handlers: MockHandler[] = [
  GET(/^\/api\/slots$/, (_r, s) => ok(slotsOf(variant(s)))),
  GET(/^\/api\/system-stats$/, (_r, s) => ok(systemStats(variant(s)))),
  GET(/^\/api\/stats\/hardware$/, (_r, s) => ok(statsHardware(variant(s)))),
  GET(/^\/api\/stats\/power$/, () => ok(statsPower())),
  GET(/^\/api\/stats\/throughput\/history$/, () => ok(throughput())),
  GET(/^\/api\/stats$/, (r, s) => ok(statsSummary(variant(s), r.url.searchParams.get('window') ?? '1h'))),
  GET(/^\/api\/stats\/usage$/, (r, s) => ok(statsUsage(variant(s), r.url.searchParams.get('window') ?? '24h'))),
  GET(/^\/api\/stats\/activity$/, (_r, s) => ok(statsActivity(variant(s)))),
  GET(/^\/api\/hardware$/, (_r, s) => ok(hardware(variant(s)))),
  GET(/^\/api\/services\/health$/, () => ok(servicesHealth())),
  GET(/^\/api\/activity$/, (r, s) => {
    const q = r.url.searchParams
    const search = (q.get('search') ?? '').toLowerCase()
    const records = activityRecords(variant(s)).filter((rec) => {
      if (q.get('category') && rec.category !== q.get('category')) return false
      if (q.get('severity') && rec.severity !== q.get('severity')) return false
      if (q.get('outcome') && rec.outcome !== q.get('outcome')) return false
      if (q.get('actor') && rec.actor !== q.get('actor')) return false
      if (search) {
        const hay = `${rec.message} ${rec.category} ${rec.action} ${rec.target ?? ''}`.toLowerCase()
        if (!hay.includes(search)) return false
      }
      return true
    })
    return ok({ records, next_since: records.length, epoch: 'e1' })
  }),
  GET(/^\/api\/journal$/, (r) => {
    const q = r.url.searchParams
    const source = q.get('source')
    const level = q.get('level')
    const search = (q.get('q') ?? '').toLowerCase()
    const all = journalEntries()
    const entries = all.entries.filter((e) => {
      if (source && !['merged', 'hal0', 'all', ''].includes(source) && !e.source.includes(source)) return false
      if (level && e.level !== level) return false
      if (search && !e.msg.toLowerCase().includes(search)) return false
      return true
    })
    return ok({ entries, next_since: entries.length })
  }),
]

/** The same routes; the long variant is chosen by the mock state, not by a second set of routes. */
export const long: MockHandler[] = handlers
