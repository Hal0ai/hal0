// Mock routes for the Slots and models area. The shapes mirror the backend routes the
// area reads (src/hal0/api/routes/slots.py, models.py, profiles.py, runner_images.py,
// providers.py). Fictional names only.
//
// The long variant (Review Focus 2: names and values longer than the samples) is
// selected by `state.variant === 'long'`; no separate handler list is needed.
import type { MockHandler, MockState } from './handlers'

interface SlotFixture {
  name: string
  status: string
  model: string | null
  type: string
  group: string
  backend: string
  device: string
  provider: string
  profile: string | null
  mem_mb: number | null
  metrics: { tokens_per_sec?: number; ctx?: number }
  metadata?: Record<string, unknown>
}

interface ProfileFixture {
  name: string
  flags: string
  resolved_flags: string
  ctx_size: number | null
  seed: boolean
  runner: string | null
  runtime_family: string
  intent: string
  used_by: string[]
  edited: boolean
  default_updated: boolean
  default: { flags: string; ctx_size: number | null } | null
}

interface ModelFixture {
  id: string
  name: string
  size_bytes: number
  capabilities: string[]
  hf_repo: string
  origin: string
  installed: boolean
  update_available?: boolean
  metadata?: { context_length?: number }
  suggested_profile?: string | null
  /** The kind and file facts a list row carries (src/hal0/services/models_service.py model_to_dict). */
  type?: string
  created?: number
  tags?: string[]
  runs_on?: string[]
  provider?: string | null
  provider_effective?: string
  mmproj?: string | null
  draft?: string | null
  chat_template?: string | null
  mtp?: boolean | null
  jinja?: boolean | null
}

interface PullFixture {
  model_id: string
  state: string
  bytes_downloaded: number
  bytes_total: number
  hf_repo: string
  error?: string
  files?: { hf_filename: string; kind: string; bytes_done: number; bytes_total: number }[]
}

interface Store {
  slots: SlotFixture[]
  models: ModelFixture[]
  profiles: ProfileFixture[]
  pulls: PullFixture[]
}

const GB = 1024 ** 3

const defaultSlots = (): SlotFixture[] => [
  {
    name: 'agent',
    status: 'serving',
    model: 'qwen3-8b-q4',
    type: 'llm',
    group: 'chat',
    backend: 'vulkan',
    device: 'gpu-vulkan',
    provider: 'llama-server',
    profile: 'agent',
    mem_mb: 6144,
    metrics: { tokens_per_sec: 42.5, ctx: 32768 },
  },
  {
    name: 'code',
    status: 'ready',
    model: 'qwen3-coder-30b-q4',
    type: 'llm',
    group: 'chat',
    backend: 'rocm',
    device: 'gpu-rocm',
    provider: 'llama-server',
    profile: 'code',
    mem_mb: 18432,
    metrics: { tokens_per_sec: 18.2, ctx: 65536 },
  },
  {
    name: 'img',
    status: 'offline',
    model: 'flux1-dev-q4',
    type: 'image',
    group: 'image',
    backend: 'rocm',
    device: 'gpu-rocm',
    provider: 'comfyui',
    profile: null,
    mem_mb: null,
    metrics: {},
  },
  {
    name: 'fast',
    status: 'warming',
    model: 'llama3-8b-q4',
    type: 'llm',
    group: 'chat',
    backend: 'vulkan',
    device: 'gpu-vulkan',
    provider: 'llama-server',
    profile: 'fast',
    mem_mb: null,
    metrics: {},
  },
  {
    name: 'broken',
    status: 'error',
    model: 'llama3-8b-q4',
    type: 'llm',
    group: 'chat',
    backend: 'vulkan',
    device: 'gpu-vulkan',
    provider: 'llama-server',
    profile: null,
    mem_mb: null,
    metrics: {},
    metadata: { error: 'The model file is missing on this box' },
  },
  {
    name: 'scratch',
    status: 'offline',
    model: null,
    type: 'llm',
    group: 'chat',
    backend: 'vulkan',
    device: 'gpu-vulkan',
    provider: 'llama-server',
    profile: null,
    mem_mb: null,
    metrics: {},
  },
  {
    name: 'stt',
    status: 'ready',
    model: 'whisper-small-q5',
    type: 'transcription',
    group: 'speech',
    backend: 'cpu',
    device: 'cpu',
    provider: 'moonshine',
    profile: null,
    mem_mb: 512,
    metrics: {},
  },
  {
    name: 'tts',
    status: 'offline',
    model: 'kokoro-82m',
    type: 'tts',
    group: 'speech',
    backend: 'cpu',
    device: 'cpu',
    provider: 'kokoro',
    profile: null,
    mem_mb: null,
    metrics: {},
  },
  {
    name: 'embed',
    status: 'ready',
    model: 'bge-m3-q4',
    type: 'embedding',
    group: 'apps',
    backend: 'npu',
    device: 'npu',
    provider: 'flm',
    profile: null,
    mem_mb: 1024,
    metrics: {},
  },
  {
    // The memory engine's own slot: bound to a model, but not a row of the Slots list.
    name: 'memory',
    status: 'offline',
    model: 'qwen3-8b-q4',
    type: 'llm',
    group: 'utility',
    backend: 'cpu',
    device: 'cpu',
    provider: 'llama-server',
    profile: null,
    mem_mb: 1024,
    metrics: {},
  },
  {
    name: 'rerank',
    status: 'offline',
    model: 'bge-reranker-q4',
    type: 'reranking',
    group: 'apps',
    backend: 'npu',
    device: 'npu',
    provider: 'flm',
    profile: null,
    mem_mb: null,
    metrics: {},
  },
]

const longSlots = (): SlotFixture[] => [
  {
    name: 'agent-with-a-very-long-configuration-name',
    status: 'serving',
    model: 'organisation-repository-model-with-a-long-identifier-q4_k_m',
    type: 'llm',
    group: 'chat',
    backend: 'vulkan',
    device: 'gpu-vulkan',
    provider: 'llama-server',
    profile: 'agent-with-a-very-long-configuration-name',
    mem_mb: 6144,
    metrics: { tokens_per_sec: 42.5, ctx: 32768 },
  },
  {
    name: 'code',
    status: 'ready',
    model: 'qwen3-coder-30b-q4',
    type: 'llm',
    group: 'chat',
    backend: 'rocm',
    device: 'gpu-rocm',
    provider: 'llama-server',
    profile: 'code',
    mem_mb: 18432,
    metrics: { tokens_per_sec: 18.2, ctx: 65536 },
  },
]

const defaultModels = (): ModelFixture[] => [
  { id: 'qwen3-8b-q4', name: 'Qwen3 8B', size_bytes: 4.6 * GB, capabilities: ['chat'], hf_repo: 'Qwen/Qwen3-8B-GGUF', origin: 'local', installed: true, metadata: { context_length: 32768 } },
  { id: 'qwen3-coder-30b-q4', name: 'Qwen3 Coder 30B', size_bytes: 18.2 * GB, capabilities: ['chat', 'tool-calling'], hf_repo: 'Qwen/Qwen3-Coder-30B-GGUF', origin: 'local', installed: true, metadata: { context_length: 65536 } },
  { id: 'flux1-dev-q4', name: 'Flux 1 Dev', size_bytes: 11.4 * GB, capabilities: ['image'], hf_repo: 'black-forest-labs/FLUX.1-dev', origin: 'local', installed: true },
  { id: 'whisper-small-q5', name: 'Whisper Small', size_bytes: 0.5 * GB, capabilities: ['transcription'], hf_repo: 'openai/whisper-small', origin: 'local', installed: true },
  { id: 'kokoro-82m', name: 'Kokoro 82M', size_bytes: 0.3 * GB, capabilities: ['tts'], hf_repo: 'hexgrad/Kokoro-82M', origin: 'local', installed: true },
  { id: 'bge-m3-q4', name: 'BGE M3', size_bytes: 1.2 * GB, capabilities: ['embed'], hf_repo: 'BAAI/bge-m3', origin: 'local', installed: true },
  { id: 'bge-reranker-q4', name: 'BGE Reranker', size_bytes: 1.1 * GB, capabilities: ['rerank'], hf_repo: 'BAAI/bge-reranker-v2-m3', origin: 'local', installed: true },
  { id: 'qwen3-235b-a22b-q4', name: 'Qwen3 235B A22B', size_bytes: 128 * GB, capabilities: ['chat'], hf_repo: 'Qwen/Qwen3-235B-A22B-GGUF', origin: 'local', installed: true },
  { id: 'llama3-8b-q4', name: 'Llama 3 8B', size_bytes: 4.9 * GB, capabilities: ['chat'], hf_repo: 'meta-llama/Llama-3-8B-Instruct-GGUF', origin: 'local', installed: false, update_available: true },
  {
    id: 'organisation-repository-model-with-a-long-identifier-q4_k_m',
    name: 'A model with a very long display name for the box',
    size_bytes: 21.7 * GB,
    capabilities: ['chat', 'vision'],
    hf_repo: 'a-very-long-organisation-name/a-very-long-repository-name',
    origin: 'local',
    installed: true,
    metadata: { context_length: 131072 },
  },
]

const TYPE_OF: Record<string, string> = { chat: 'llm', image: 'image', transcription: 'transcription', tts: 'tts', embed: 'embedding', rerank: 'reranking' }
const LANES_OF: Record<string, string[]> = { llm: ['gpu-rocm', 'gpu-vulkan', 'cpu'], embedding: ['gpu-vulkan', 'cpu'], reranking: ['gpu-vulkan', 'cpu'], transcription: ['cpu', 'npu'], tts: ['cpu'], image: ['gpu-rocm'] }

/** A list row as the route serves it: the kind, when it was added, and where it can run. */
function listRow(m: ModelFixture, i: number): ModelFixture {
  const type = m.type ?? TYPE_OF[m.capabilities[0]] ?? 'llm'
  return {
    mtp: null,
    jinja: null,
    chat_template: null,
    provider: null,
    mmproj: null,
    draft: null,
    tags: [],
    ...m,
    type,
    created: m.created ?? 1_760_000_000 + i * 86_400,
    runs_on: m.runs_on ?? LANES_OF[type] ?? ['cpu'],
    provider_effective: m.provider_effective ?? 'llama-server',
  }
}

const catalogue = () => ({
  pullable: [
    { id: 'qwen3-14b', display_name: 'Qwen3 14B', description: 'A general model for chat and tools.', family: 'qwen', size_gb: 8.9, vram_gb_min: 12, license: 'Apache-2.0', license_url: 'https://example.invalid/license', hf_repo: 'Qwen/Qwen3-14B-GGUF', hf_file: 'qwen3-14b-q4_k_m.gguf', mmproj_file: '', context_length: 40960 },
    { id: 'llama3-70b', display_name: 'Llama 3 70B', description: 'A big model for hard work.', family: 'llama', size_gb: 42.5, vram_gb_min: 48, license: 'Llama-3', license_url: 'https://example.invalid/license', hf_repo: 'meta-llama/Llama-3-70B-Instruct-GGUF', hf_file: 'llama3-70b-q4_k_m.gguf', mmproj_file: '', context_length: 8192 },
    { id: 'pixtral-12b', display_name: 'Pixtral 12B', description: 'A model that reads images.', family: 'pixtral', size_gb: 7.2, vram_gb_min: 16, license: 'Pixtral', license_url: 'https://example.invalid/license', hf_repo: 'mistralai/Pixtral-12B-GGUF', hf_file: 'pixtral-12b-q4_k_m.gguf', mmproj_file: 'pixtral-12b-mmproj-f16.gguf', context_length: 32768 },
    {
      id: 'a-model-with-a-very-long-catalog-identifier',
      display_name: 'A catalog entry with a very long display name',
      description: 'A long description that has to be cut with an ellipsis and kept in a tip.',
      family: 'long',
      size_gb: 30.4,
      vram_gb_min: 40,
      license: 'Apache-2.0',
      license_url: 'https://example.invalid/license',
      hf_repo: 'a-very-long-organisation-name/a-very-long-repository-name',
      hf_file: 'model-q4_k_m.gguf',
      mmproj_file: '',
      context_length: 131072,
    },
  ],
  counts: { pullable: 4, total: 4 },
})

const defaultPulls = (): PullFixture[] => [
  { model_id: 'qwen3-14b', state: 'running', bytes_downloaded: 3.1 * GB, bytes_total: 8.9 * GB, hf_repo: 'Qwen/Qwen3-14B-GGUF' },
  { model_id: 'llama3-70b', state: 'failed', bytes_downloaded: 0.4 * GB, bytes_total: 42.5 * GB, hf_repo: 'meta-llama/Llama-3-70B-Instruct-GGUF', error: 'The download stopped' },
]

const defaultProfiles = (): ProfileFixture[] => [
  { name: 'agent', flags: '-fa on -ctk q8_0 -np 4', resolved_flags: '-fa on -ctk q8_0 -np 4', ctx_size: 32768, seed: true, runner: 'standard', runtime_family: 'llama-server', intent: 'Long-context agent', used_by: ['agent'], edited: false, default_updated: false, default: null },
  { name: 'code', flags: '-fa on -ctk q8_0 -np 2', resolved_flags: '-fa on -ctk q8_0 -np 2', ctx_size: 65536, seed: true, runner: 'standard', runtime_family: 'llama-server', intent: 'Coding agent', used_by: ['code'], edited: true, default_updated: true, default: { flags: '-fa on -ctk q8_0 -np 2', ctx_size: 32768 } },
  { name: 'fast', flags: '-fa on -np 8', resolved_flags: '-fa on -np 8', ctx_size: 8192, seed: false, runner: 'standard', runtime_family: 'llama-server', intent: 'Short answers', used_by: ['fast'], edited: false, default_updated: false, default: null },
]

const runnerImages = () => ({
  images: [
    { id: 'standard', image: 'ghcr.invalid/hal0/llamacpp-standard', tag: '2026.12.1', tags: [{ tag: '2026.12.1', digest: 'sha256:aaaa', size_bytes: 4.2 * GB }, { tag: '2026.11.4', digest: 'sha256:bbbb' }], store_state: 'present', downloaded: true, title: 'Standard', tier: 'default' },
    { id: 'cpu', image: 'ghcr.invalid/hal0/llamacpp-cpu', tag: '2026.12.1', tags: [{ tag: '2026.12.1', digest: 'sha256:cccc', size_bytes: 1.1 * GB }], store_state: 'present', downloaded: true, title: 'CPU', tier: 'default' },
    { id: 'flm', image: 'ghcr.invalid/hal0/flm-npu', tag: '2026.12.1', tags: [{ tag: '2026.12.1', digest: 'sha256:dddd', size_bytes: 2.4 * GB }], store_state: 'present', downloaded: true, title: 'NPU (FastFlowLM)', tier: 'default' },
    { id: 'kokoro', image: 'ghcr.invalid/hal0/kokoro', tag: '2026.12.1', tags: [{ tag: '2026.12.1', digest: 'sha256:eeee', size_bytes: 0.9 * GB }], store_state: 'missing', downloaded: false, title: 'Kokoro speech', tier: 'default' },
  ],
  families: [
    { family: 'standard', build: '2026.12.1', engine: 'llama-server', device: 'gpu', lanes: ['rocm', 'vulkan'], title: 'Standard', tier: 'default', effective_ref: 'ghcr.invalid/hal0/llamacpp-standard:2026.12.1', source: 'default', store_state: 'present', slots: ['agent', 'code'], pinned_slots: [], newest_release: { tag: '2026.12.4', digest: 'sha256:ffff' }, update_available: true },
    { family: 'cpu', build: '2026.12.1', engine: 'llama-server', device: 'cpu', lanes: ['cpu'], title: 'CPU', tier: 'default', effective_ref: 'ghcr.invalid/hal0/llamacpp-cpu:2026.12.1', source: 'default', store_state: 'present', slots: ['stt'], pinned_slots: [], newest_release: { tag: '2026.12.1', digest: 'sha256:cccc' }, update_available: false },
    { family: 'flm', build: '2026.12.1', engine: 'flm', device: 'npu', lanes: ['npu'], title: 'NPU (FastFlowLM)', tier: 'default', effective_ref: 'ghcr.invalid/hal0/flm-npu:2026.12.1', source: 'default', store_state: 'present', slots: ['embed'], pinned_slots: [], newest_release: { tag: '2026.12.1', digest: 'sha256:dddd' }, update_available: false },
    { family: 'kokoro', build: '2026.12.1', engine: 'kokoro', device: 'cpu', lanes: ['cpu'], title: 'Kokoro speech', tier: 'default', effective_ref: 'ghcr.invalid/hal0/kokoro:2026.12.1', source: 'default', store_state: 'missing', slots: [], pinned_slots: [], newest_release: { tag: '2026.12.1', digest: 'sha256:eeee' }, update_available: false },
  ],
})

const upstreams = () => [
  {
    name: 'a-provider',
    kind: 'remote',
    url: 'https://models.example.invalid/v1',
    description: 'Models that run somewhere else',
    models: [
      { id: 'provider-model-1', name: 'Provider model one', size_bytes: 3.2 * GB, metadata: { context_length: 16384 } },
      { id: 'provider-model-2', name: 'Provider model two', size_bytes: 6.4 * GB, metadata: { context_length: 32768 } },
    ],
  },
]

const stores = new WeakMap<MockState, Store>()

function storeFor(state: MockState): Store {
  const found = stores.get(state)
  if (found) return found
  const long = state.variant === 'long'
  const store: Store = {
    slots: long ? longSlots() : defaultSlots(),
    models: defaultModels(),
    profiles: defaultProfiles(),
    pulls: defaultPulls(),
  }
  stores.set(state, store)
  return store
}

/** The tune a profile's flags and context give, with the slot's own `[tune]` laid over it. */
function tuneFor(flags: string, ctx: number | null, own: Record<string, unknown>) {
  const num = (re: RegExp) => {
    const m = re.exec(flags)
    return m ? Number(m[1]) : null
  }
  const text = (re: RegExp) => re.exec(flags)?.[1] ?? null
  const profile: Record<string, unknown> = {
    ctx_size: ctx,
    parallel: num(/(?:-np|--parallel)\s+(\d+)/),
    batch_size: num(/(?:-b|--batch-size)\s+(\d+)/),
    ubatch_size: num(/(?:-ub|--ubatch-size)\s+(\d+)/),
    kv_cache_type: text(/(?:-ctk|--cache-type-k)\s+(\S+)/),
    flash_attn: text(/(?:-fa|--flash-attn)\s+(\S+)/),
  }
  const sources: Record<string, string> = {}
  const out: Record<string, unknown> = { vision: 'auto', speculation: 'auto', enable_thinking: null, reasoning_effort: 'default', reasoning_budget: -1 }
  for (const k of Object.keys(profile)) {
    const set = own[k] !== undefined && own[k] !== null
    out[k] = set ? own[k] : profile[k]
    sources[k] = set ? 'slot' : 'profile'
  }
  return { ...out, sources, reasoning_effort_unavailable: null, tune_unavailable: {} }
}

const ok = (body: unknown) => ({ status: 200, body })
const missing = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })

interface RepoFile {
  id: string
  quant: string
  bytes: number
}
/** Quantisations a mock repository offers; sizes are the file's. */
const repoFiles = (repo: string): RepoFile[] => {
  const base = repo.split('/').pop()?.replace(/-GGUF$/i, '') ?? 'model'
  const scale = repo.includes('70B') ? 8 : repo.includes('4B') ? 0.5 : 1
  return [
    { id: `${base}-Q8_0.gguf`, quant: 'Q8_0', bytes: 8.5 * GB * scale },
    { id: `${base}-Q6_K.gguf`, quant: 'Q6_K', bytes: 6.6 * GB * scale },
    { id: `${base}-Q4_K_M.gguf`, quant: 'Q4_K_M', bytes: 5 * GB * scale },
  ]
}
const repoProjectors = (repo: string): RepoFile[] => {
  if (!/vl|vision/i.test(repo)) return []
  return [
    { id: 'mmproj-F32.gguf', quant: 'F32', bytes: 1.6 * GB },
    { id: 'mmproj-F16.gguf', quant: 'F16', bytes: 0.8 * GB },
    { id: 'mmproj-Q8_0.gguf', quant: 'Q8_0', bytes: 0.45 * GB },
  ]
}
const SCAN_ROOT = '/models'
const ID = '([^/]+)'

export const handlers: MockHandler[] = [
  {
    // The NPU tab reads occupancy; this box has no NPU.
    method: 'GET',
    path: /^\/api\/npu\/occupancy$/,
    reply: () => ok({ present: false, slots: [] }),
  },
  {
    // The NPU Models panel reads the ggml-xdna fit of the GGUF chat models; none on this box.
    method: 'GET',
    path: /^\/api\/runners\/xdna\/fit$/,
    reply: () => ok({ models: {} }),
  },
  {
    // The ggml-xdna slot form lists the engine knobs; the mock box has no NPU, so the list is short.
    method: 'GET',
    path: /^\/api\/runners\/xdna\/knobs$/,
    reply: () => ok({
      pmodes: ['default', 'balanced', 'turbo'],
      env: [
        { name: 'GGML_XDNA_HEAD', default: '1', doc: 'Head dispatch mode.', fixed: false },
        { name: 'GGML_XDNA_PGEMM_GLU_A', default: '0', doc: 'Pinned by hal0.', fixed: true },
      ],
      host_xrt: { doc: '/opt/xilinx/xrt' },
    }),
  },
  {
    // The NPU Engines panel refreshes the FastFlowLM catalogue.
    method: 'GET',
    path: /^\/api\/slots\/flm\/models$/,
    reply: () => ok({ models: [], probe_ok: true }),
  },
  {
    // Runtimes and engine knobs for the profile form; none on the mock box.
    method: 'GET',
    path: /^\/api\/system-info$/,
    reply: () => ok({}),
  },
  {
    // The swap dialog's memory-fit check.
    method: 'POST',
    path: /^\/api\/models\/feasibility$/,
    reply: () => ok({ results: [{ model_id: 'mock', verdict: 'fits', needed_mb: 8192, gtt_free_mb: 40960, gtt_total_mb: 65536, ctx: null, ctx_source: null }] }),
  },
  {
    method: 'GET',
    path: /^\/api\/slots$/,
    // The real list carries both: `state` from the snapshot and `status` added by the serialiser.
    reply: (_req, state) => ok(storeFor(state).slots.map((s) => ({ ...s, state: (s as { state?: string }).state ?? s.status }))),
  },
  {
    method: 'POST',
    path: /^\/api\/slots$/,
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      const name = String(body.name ?? '').trim()
      if (!name) return { status: 400, body: { error: { code: 'slots.bad_name', message: 'A slot needs a name' } } }
      const store = storeFor(state)
      if (store.slots.some((s) => s.name === name)) {
        return { status: 409, body: { error: { code: 'slots.duplicate', message: 'That name is taken' } } }
      }
      const slot: SlotFixture = {
        name,
        status: 'offline',
        model: typeof body.model === 'string' ? body.model : null,
        type: String(body.type ?? 'llm'),
        group: 'chat',
        backend: 'vulkan',
        device: 'gpu-vulkan',
        provider: 'llama-server',
        profile: typeof body.profile === 'string' ? body.profile : null,
        mem_mb: null,
        metrics: {},
      }
      store.slots.push(slot)
      return ok(slot)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/slots/${ID}/resolved$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}/resolved$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const slot = storeFor(state).slots.find((s) => s.name === name)
      if (!slot) return missing()
      const argv = slot.model ? ['llama-server', '-m', String(slot.model), '--port', '8101', '-fa', 'on'] : null
      const store = storeFor(state)
      const asked = req.url.searchParams.get('profile') ?? String((slot as { profile?: string }).profile ?? '')
      const prof = store.profiles.find((p) => p.name === asked)
      const own = ((slot as { tune?: Record<string, unknown> }).tune ?? {}) as Record<string, unknown>
      return ok({ name, argv, provenance: [], removed: 0, footprint: null, tune_effective: tuneFor(prof?.flags ?? '', prof?.ctx_size ?? null, own) })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/slots/${ID}/config$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}/config$`)) as RegExpMatchArray
      const slot = storeFor(state).slots.find((s) => s.name === decodeURIComponent(m[1])) as (SlotFixture & { tune?: object; n_gpu_layers?: number; threads?: number }) | undefined
      if (!slot) return missing()
      return ok({ name: slot.name, profile: (slot as { profile?: string }).profile ?? null, tune: slot.tune ?? {}, n_gpu_layers: slot.n_gpu_layers ?? -1, threads: slot.threads ?? 0 })
    },
  },
  {
    method: 'PUT',
    path: new RegExp(`^/api/slots/${ID}/config$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}/config$`)) as RegExpMatchArray
      const slot = storeFor(state).slots.find((s) => s.name === decodeURIComponent(m[1])) as (SlotFixture & { tune?: Record<string, unknown>; n_gpu_layers?: number; threads?: number; profile?: string }) | undefined
      if (!slot) return missing()
      const body = (req.body ?? {}) as Record<string, unknown>
      const bad = (k: string) => ({ status: 400, body: { error: { code: 'slot.config_invalid', message: `${k} is not valid` } } })
      if (typeof body.profile === 'string') slot.profile = body.profile
      if (typeof body.n_gpu_layers === 'number') slot.n_gpu_layers = body.n_gpu_layers
      if (typeof body.threads === 'number') slot.threads = body.threads
      if (body.tune && typeof body.tune === 'object') {
        const tune = { ...(slot.tune ?? {}) }
        for (const [k, v] of Object.entries(body.tune as Record<string, unknown>)) {
          if (!['ctx_size', 'parallel', 'batch_size', 'ubatch_size', 'kv_cache_type', 'flash_attn', 'vision', 'speculation'].includes(k)) return bad(k)
          if (v === null) delete tune[k]
          else tune[k] = v
        }
        slot.tune = tune
      }
      return ok({ name: slot.name })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/slots/${ID}/(load|unload|restart|swap)$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}/(load|unload|restart|swap)$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const action = m[2]
      const store = storeFor(state)
      const slot = store.slots.find((s) => s.name === name)
      if (!slot) return missing()
      if (action === 'unload') slot.status = 'offline'
      else if (action === 'restart') slot.status = 'ready'
      else if (action === 'swap') {
        const body = (req.body ?? {}) as Record<string, unknown>
        if (typeof body.model_id !== 'string') return { status: 400, body: { detail: 'swap.missing_model' } }
        slot.model = body.model_id
        slot.status = 'ready'
      } else slot.status = 'ready'
      return ok(slot)
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/slots/${ID}/rename$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}/rename$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const body = (req.body ?? {}) as Record<string, unknown>
      const next = String(body.new_name ?? body.name ?? '').trim()
      const store = storeFor(state)
      const slot = store.slots.find((s) => s.name === name)
      if (!slot) return missing()
      if (!next) return { status: 400, body: { error: { code: 'slots.bad_name', message: 'A slot needs a name' } } }
      slot.name = next
      return ok(slot)
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/slots/${ID}$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/slots/${ID}$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const store = storeFor(state)
      const before = store.slots.length
      store.slots = store.slots.filter((s) => s.name !== name)
      if (store.slots.length === before) return missing()
      return ok({ ok: true })
    },
  },
  {
    method: 'GET',
    path: /^\/api\/models$/,
    reply: (_req, state) => ok({ models: storeFor(state).models.map(listRow), count: storeFor(state).models.length }),
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/models/${ID}/files$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/models/${ID}/files$`)) as RegExpMatchArray
      const model = storeFor(state).models.find((x) => x.id === decodeURIComponent(m[1]))
      if (!model) return { status: 404, body: { error: { code: 'model.not_found', message: 'Not found' } } }
      return ok({ model_id: model.id, ok: true, files: [{ role: 'weights', name: `${model.id}.gguf`, exists: true, size_bytes: model.size_bytes, format: 'gguf', quant: 'Q4_K_M', readable: true }] })
    },
  },
  {
    method: 'PUT',
    path: new RegExp(`^/api/models/${ID}$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/models/${ID}$`)) as RegExpMatchArray
      const store = storeFor(state)
      const model = store.models.find((x) => x.id === decodeURIComponent(m[1]))
      if (!model) return { status: 404, body: { error: { code: 'model.not_found', message: 'Not found' } } }
      const body = (req.body ?? {}) as Record<string, unknown>
      if ('suggested_profile' in body) {
        const v = body.suggested_profile
        if (v !== null && !store.profiles.some((p) => p.name === v)) return { status: 400, body: { error: { code: 'model.suggested_profile_unknown', message: `suggested_profile ${String(v)} is not a profile` } } }
        model.suggested_profile = v as string | null
      }
      // The file facts (src/hal0/api/routes/models.py update_model): a key present replaces, null clears.
      const refuse = (code: string, message: string, details?: Record<string, unknown>) => ({ status: 422, body: { error: { code, message, details } } })
      if (typeof body.mmproj === 'string' && !body.mmproj.startsWith('/models/')) return refuse('model.mmproj_outside_store', 'the projector must sit inside a model folder')
      if (typeof body.draft === 'string' && body.draft.includes('mismatch')) return refuse('model.draft_mismatch', 'drafter does not fit this model', { reasons: ['hidden size 4096 differs from 5120'] })
      if (typeof body.provider === 'string' && !['llama-server', 'flm', 'kokoro', 'qwen3tts', 'moonshine', 'comfyui', 'halogen'].includes(body.provider)) return refuse('model.provider_invalid', 'unknown engine')
      for (const k of ['chat_template', 'provider', 'mtp', 'jinja', 'mmproj', 'draft'] as const) {
        if (k in body) (model as unknown as Record<string, unknown>)[k] = body[k] ?? null
      }
      return ok(model)
    },
  },
  {
    method: 'GET',
    path: /^\/api\/chat-templates$/,
    reply: () => ok([{ id: 'auto', label: 'Auto (GGUF embedded)', valid: true, error: null }, { id: 'chatml', label: 'chatml', valid: true, error: null }, { id: 'llama3', label: 'llama3', valid: true, error: null }, { id: 'old-gemma', label: 'old-gemma', valid: false, error: 'the template does not render a system turn' }]),
  },
  {
    method: 'GET',
    path: /^\/api\/meta\/enums$/,
    reply: () => ok({ runtime_families: ['llama-server', 'flm', 'kokoro', 'qwen3tts', 'moonshine', 'comfyui', 'halogen'] }),
  },
  {
    method: 'GET',
    path: /^\/api\/models\/catalogue$/,
    reply: () => ok(catalogue()),
  },
  {
    method: 'GET',
    path: /^\/api\/models\/pulls$/,
    reply: (_req, state) => {
      const store = storeFor(state)
      // A pull started from the add dialog moves on each poll and ends as a model on the box.
      for (const p of store.pulls) {
        if (p.state !== 'running' || !p.files) continue
        p.bytes_downloaded = Math.min(p.bytes_total, p.bytes_downloaded + p.bytes_total / 4)
        let left = p.bytes_downloaded
        for (const f of p.files) {
          f.bytes_done = Math.min(f.bytes_total, left)
          left -= f.bytes_done
        }
        if (p.bytes_downloaded >= p.bytes_total) {
          p.state = 'completed'
          if (!store.models.some((m) => m.id === p.model_id)) store.models.push({ ...defaultModels()[0], id: p.model_id, name: p.model_id, size_bytes: p.bytes_total })
        }
      }
      return ok(store.pulls)
    },
  },
  {
    method: 'POST',
    path: /^\/api\/models\/inspect$/,
    reply: (req) => {
      const repo = String(((req.body ?? {}) as Record<string, unknown>).hf_repo ?? '')
      if (repo === 'mock/empty') return ok({ variants: [], mmproj: [], drafts: [], tags: [], metadata: {} })
      return ok({
        variants: repoFiles(repo).map((f) => ({ id: f.id, quant: f.quant, size_bytes: f.bytes, complete: true, parts: 1 })),
        mmproj: repoProjectors(repo).map((f) => ({ id: f.id, quant: f.quant, size_bytes: f.bytes })),
        drafts: [{ id: 'draft-Q8_0.gguf', repo, size_bytes: 0.5 * GB, kind_hint: 'draft' }],
        tags: [],
        metadata: {},
      })
    },
  },
  {
    method: 'POST',
    path: /^\/api\/models\/inspect-draft$/,
    reply: () => ok({ fit: { ok: true } }),
  },
  {
    method: 'POST',
    path: /^\/api\/models\/suggest-quant$/,
    reply: (req) => {
      // The same rule as the backend (src/hal0/slots/capacity.py), on a 32 GB box.
      const options = (((req.body ?? {}) as Record<string, unknown>).options ?? []) as { quant: string; size_bytes: number }[]
      const pool = 32 * GB
      const fits = (o: { size_bytes: number }) => o.size_bytes + 0.5 * GB <= pool
      const pick = (names: string[], share: number | null) => options.find((o) => names.includes(o.quant) && fits(o) && (share === null || o.size_bytes <= share * pool))
      const best = pick(['Q8_0'], 0.08) ?? pick(['Q6_K', 'Q5_K_M'], 0.2) ?? pick(['Q4_K_M'], null) ?? options.filter(fits).sort((a, b) => b.size_bytes - a.size_bytes)[0] ?? options[0]
      if (!best) return ok({ quant: null, size_bytes: null, needed_mb: null, fits_now: null, reason: 'no quantisations to choose from', pool_mb: 32768, free_mb: 32768 })
      return ok({ quant: best.quant, size_bytes: best.size_bytes, needed_mb: best.size_bytes / 1048576, fits_now: fits(best), reason: `${best.quant} takes about ${Math.round((best.size_bytes / pool) * 100)}% of this box's memory and fits now`, pool_mb: 32768, free_mb: 32768 })
    },
  },
  {
    method: 'GET',
    path: /^\/api\/hf\/search$/,
    reply: (req) => {
      const q = (req.url.searchParams.get('q') ?? '').toLowerCase()
      const all = ['Qwen/Qwen3-8B-GGUF', 'Qwen/Qwen3-VL-8B-GGUF', 'meta-llama/Llama-3-70B-Instruct-GGUF']
      return ok({ results: q === 'nothing' ? [] : all.filter((r) => r.toLowerCase().includes(q) || q === 'qwen').map((id) => ({ id, downloads: 1000, likes: 10, gated: false, pipeline_tag: 'text-generation', library: 'gguf', last_modified: '' })) })
    },
  },
  {
    method: 'POST',
    path: /^\/api\/models\/scan\/preview$/,
    reply: (req) => {
      const body = (req.body ?? {}) as { paths?: string[] }
      const path = String(body.paths?.[0] ?? '')
      if (!path.startsWith(SCAN_ROOT)) return ok({ preview: [], skipped: [{ path, reason: 'outside_model_roots' }] })
      if (path.endsWith('/empty')) return ok({ preview: [], skipped: [] })
      const row = (name: string, quant: string, gb: number, vision = false) => ({ path: `${path}/${name}`, kind: 'gguf', suggested_name: name.replace(/\.gguf$/, ''), size_bytes: gb * GB, context_length: 32768, suggested_capabilities: vision ? ['chat', 'vision'] : ['chat'], raw_hints: { quant } })
      return ok({
        preview: [row('mock-8b-Q4_K_M.gguf', 'Q4_K_M', 5), row('mock-vl-8b-Q8_0.gguf', 'Q8_0', 8.5, true), row('refused-Q4_K_M.gguf', 'Q4_K_M', 4), { path: `${path}/notes.bin`, kind: 'unknown', suggested_name: 'notes', size_bytes: 1024, suggested_capabilities: [], raw_hints: {} }],
        skipped: [{ path: `${path}/other-image.safetensors`, reason: 'image_asset' }],
      })
    },
  },
  {
    method: 'POST',
    path: /^\/api\/models\/scan$/,
    reply: (req, state) => {
      const store = storeFor(state)
      const rows = (((req.body ?? {}) as Record<string, unknown>).rows ?? []) as { path: string; id: string }[]
      const added: string[] = []
      const skipped: { path: string; reason: string }[] = []
      for (const r of rows) {
        // One file the registry refuses, to draw a partly failed commit.
        if (r.path.includes('refused')) skipped.push({ path: r.path, reason: 'models.already_exists' })
        else {
          store.models.push({ ...defaultModels()[0], id: r.id, name: r.id })
          added.push(r.id)
        }
      }
      return { status: 201, body: { added, skipped } }
    },
  },
  {
    method: 'DELETE',
    path: /^\/api\/models\/pulls\/([^/]+)$/,
    reply: (req, state) => {
      const id = decodeURIComponent((req.url.pathname.match(/^\/api\/models\/pulls\/([^/]+)$/) as RegExpMatchArray)[1])
      const store = storeFor(state)
      store.pulls = store.pulls.filter((p) => p.model_id !== id)
      return { status: 204, body: null }
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/models/${ID}/pull/cancel$`),
    reply: (req, state) => {
      const id = decodeURIComponent((req.url.pathname.match(new RegExp(`^/api/models/${ID}/pull/cancel$`)) as RegExpMatchArray)[1])
      const job = storeFor(state).pulls.find((p) => p.model_id === id)
      if (job) job.state = 'cancelled'
      return ok({ ok: true })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/models/${ID}/pull$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/models/${ID}/pull$`)) as RegExpMatchArray
      const id = decodeURIComponent(m[1])
      const store = storeFor(state)
      const body = (req.body ?? {}) as Record<string, unknown>
      const repo = typeof body.hf_repo === 'string' ? body.hf_repo : 'Qwen/Qwen3-8B-GGUF'
      const file = typeof body.hf_filename === 'string' ? body.hf_filename : `${id}.gguf`
      const mm = typeof body.mmproj_filename === 'string' ? body.mmproj_filename : null
      // Starting again replaces a failed or stopped job of the same model (resume).
      store.pulls = store.pulls.filter((p) => !(p.model_id === id && p.state !== 'running'))
      if (!store.pulls.some((p) => p.model_id === id)) {
        const main = repoFiles(repo).find((f) => f.id === file)?.bytes ?? 4 * GB
        const side = mm ? (repoProjectors(repo).find((f) => f.id === mm)?.bytes ?? 0.8 * GB) : 0
        const job: PullFixture = {
          model_id: id,
          state: 'running',
          bytes_downloaded: 0,
          bytes_total: main + side,
          hf_repo: repo,
          files: [{ hf_filename: file, kind: 'model', bytes_done: 0, bytes_total: main }, ...(mm ? [{ hf_filename: mm, kind: 'mmproj', bytes_done: 0, bytes_total: side }] : [])],
        }
        if (repo === 'mock/no-disk') Object.assign(job, { state: 'failed', error: 'insufficient disk for the download', bytes_downloaded: 0.2 * GB })
        if (repo === 'mock/flaky') Object.assign(job, { state: 'failed', error: 'The connection dropped', bytes_downloaded: 1 * GB })
        store.pulls.push(job)
      }
      return ok({ ok: true })
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/models/${ID}$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/models/${ID}$`)) as RegExpMatchArray
      const id = decodeURIComponent(m[1])
      const store = storeFor(state)
      const before = store.models.length
      store.models = store.models.filter((x) => x.id !== id)
      if (store.models.length === before) return missing()
      // Like the server: a slot that held the model is left empty, not refused.
      const affected = store.slots.filter((s) => s.model === id).map((s) => s.name)
      store.slots = store.slots.map((s) => (s.model === id ? { ...s, model: null, status: 'offline' } : s))
      return ok({ ok: true, id, deleted: true, affected_slots: affected })
    },
  },
  {
    method: 'GET',
    path: /^\/api\/profiles$/,
    reply: (_req, state) => ok(storeFor(state).profiles),
  },
  {
    method: 'POST',
    path: /^\/api\/profiles$/,
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      const name = String(body.name ?? '').trim()
      const store = storeFor(state)
      if (store.profiles.some((p) => p.name === name)) {
        return { status: 409, body: { error: { code: 'profiles.duplicate', message: 'That name is taken' } } }
      }
      const profile: ProfileFixture = {
        name,
        flags: String(body.flags ?? ''),
        resolved_flags: String(body.flags ?? ''),
        ctx_size: typeof body.ctx_size === 'number' ? body.ctx_size : null,
        seed: false,
        runner: typeof body.runner === 'string' ? body.runner : null,
        runtime_family: 'llama-server',
        intent: typeof body.intent === 'string' ? body.intent : '',
        used_by: [],
        edited: false,
        default_updated: false,
        default: null,
      }
      store.profiles.push(profile)
      return ok(profile)
    },
  },
  {
    method: 'PUT',
    path: new RegExp(`^/api/profiles/${ID}$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/profiles/${ID}$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const body = (req.body ?? {}) as Record<string, unknown>
      const store = storeFor(state)
      const profile = store.profiles.find((p) => p.name === name)
      if (!profile) return missing()
      if (profile.seed && !profile.default) profile.default = { flags: profile.flags, ctx_size: profile.ctx_size }
      if (typeof body.ctx_size === 'number') profile.ctx_size = body.ctx_size
      if (typeof body.flags === 'string') profile.flags = body.flags
      if (typeof body.intent === 'string') profile.intent = body.intent
      if (profile.seed && profile.default) profile.edited = profile.ctx_size !== profile.default.ctx_size || profile.flags !== profile.default.flags
      return ok(profile)
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/profiles/${ID}/restore$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/profiles/${ID}/restore$`)) as RegExpMatchArray
      const profile = storeFor(state).profiles.find((p) => p.name === decodeURIComponent(m[1]))
      if (!profile) return missing()
      if (!profile.seed) return { status: 409, body: { error: { code: 'profiles.not_seed', message: 'Not a built-in profile' } } }
      if (profile.default) {
        profile.ctx_size = profile.default.ctx_size
        profile.flags = profile.default.flags
        profile.resolved_flags = profile.default.flags
      }
      profile.edited = false
      profile.default_updated = false
      return ok(profile)
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/profiles/${ID}$`),
    reply: (req, state) => {
      const m = req.url.pathname.match(new RegExp(`^/api/profiles/${ID}$`)) as RegExpMatchArray
      const name = decodeURIComponent(m[1])
      const store = storeFor(state)
      const profile = store.profiles.find((p) => p.name === name)
      if (!profile) return missing()
      if (profile.seed) return { status: 409, body: { error: { code: 'profiles.seed_immutable', message: 'Built-in profiles are read-only' } } }
      store.profiles = store.profiles.filter((p) => p.name !== name)
      return ok({ ok: true })
    },
  },
  {
    method: 'GET',
    path: /^\/api\/runner-images$/,
    reply: () => ok(runnerImages()),
  },
  {
    method: 'GET',
    path: /^\/api\/hardware$/,
    reply: () =>
      ok({
        vram_total_mb: 32768,
        gtt_total_mb: 0,
        ram_total_mb: 32768,
        cpu_model: 'Desktop CPU',
        cpu_cores: 16,
        cpu_threads: 32,
        gpu_name: 'Integrated GPU',
        gpu_display_name: 'Radeon Graphics',
        gpus: [{ name: 'Radeon Graphics', vendor: 'amd', compute_capable: true, vulkan_capable: true }],
        npu: { present: true, vendor: 'amd', name: 'XDNA 2', driver: 'amdxdna', columns: 16, ctx: 4096 },
        memory_kind: 'unified',
        disk_free_mb: 900 * 1024,
        disk_total_mb: 2048 * 1024,
      }),
  },
  {
    method: 'GET',
    path: /^\/api\/backends$/,
    reply: () => ok([]),
  },
  {
    method: 'DELETE',
    path: /^\/api\/backends\/([^/]+)$/,
    reply: () => ok({ ok: true }),
  },
  {
    method: 'POST',
    path: /^\/api\/runner-images\/sync$/,
    reply: () => ok({ ok: true }),
  },
  {
    method: 'POST',
    path: /^\/api\/runner-images\/restart-affected$/,
    reply: () => ok({ ok: true }),
  },
  {
    method: 'POST',
    path: /^\/api\/runner-images\/([^/]+)\/pull$/,
    reply: () => ok({ ok: true }),
  },
  {
    method: 'DELETE',
    path: /^\/api\/runner-images\/([^/]+)\/tags\/([^/]+)$/,
    reply: () => ok({ ok: true }),
  },
  {
    method: 'GET',
    path: /^\/api\/upstreams$/,
    reply: () => ok(upstreams()),
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/upstreams/${ID}/test$`),
    reply: (req) => {
      const m = req.url.pathname.match(new RegExp(`^/api/upstreams/${ID}/test$`)) as RegExpMatchArray
      return ok({ name: decodeURIComponent(m[1]), ok: true, latency_ms: 42 })
    },
  },
]
