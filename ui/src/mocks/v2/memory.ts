import type { MockHandler, MockState } from './handlers'
import type { Bank, MemoryItem } from '../../api/v2/types'

/**
 * Handlers for the memory area. Each lane fills this file and its own long variant.
 *
 * The banks carry the 2.0 bank ids (hal0:shared, hal0:agent:<name>); the shared
 * fixture file still holds the 1.x ids, so this file owns the memory data.
 */

interface BankRow extends Bank {
  last_result: string | null
  waiting?: number
  failed?: number
}

interface KnowledgePageRow {
  id: string
  title: string
  bank: string
  state: 'fresh' | 'stale'
  updated_at: string
  mental_model_id?: string
}

interface MentalModelRow {
  /** The engine's `is_stale`: memories newer than the last refresh. */
  is_stale?: boolean
  id: string
  name: string
  bank: string
  on: boolean
  refreshed_at: string | null
}

const T = '2026-12-08T09:00:00Z'

const BANKS: BankRow[] = [
  { id: 'hal0:shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 128, last_result: '7 written' },
  { id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 34, last_result: null },
  { id: 'hal0:agent:builder', name: 'builder', kind: 'private', agent: 'builder', consolidation: true, memories: 12, last_result: '3 promoted' },
  { id: 'hal0:agent:scout', name: 'scout', kind: 'private', agent: 'scout', consolidation: false, memories: 5, last_result: null },
]

const MEMORIES: MemoryItem[] = [
  { id: 'mem-1', text: 'The site deploys from the main branch.', bank: 'hal0:shared', tags: ['project:website', 'plan:pricing'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', install: null, run: null, promoted_from: null, created_at: T },
  { id: 'mem-2', text: 'Prices come from lib/prices.ts; the yearly toggle only changes which column is shown.', bank: 'hal0:shared', tags: ['project:website', 'agent:builder'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', install: 'inst-1', run: 'run-4f2b', promoted_from: null, created_at: T },
  { id: 'mem-3', text: 'The copy matched the plan. The yearly price is two months free.', bank: 'hal0:shared', tags: ['project:website', 'agent:scout'], kind: 'event', agent: 'scout', source: 'hermes', durable: true, sources: [], state: 'valid', install: null, run: 'run-4f2c', promoted_from: null, created_at: T },
  { id: 'mem-4', text: 'The pricing toggle is a client component, and its prices come from lib/prices.ts.', bank: 'hal0:shared', tags: ['project:website', 'agent:builder'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', install: 'inst-1', run: 'run-4f2b', promoted_from: 'mem-5', created_at: T },
  { id: 'mem-5', text: 'The pricing toggle is a client component, and its prices come from lib/prices.ts.', bank: 'hal0:agent:builder', tags: ['project:website'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', install: 'inst-1', run: 'run-4f2b', promoted_from: null, created_at: T },
  { id: 'mem-6', text: 'Playwright runs headless here. The toggle test waits for the price text to change before it checks.', bank: 'hal0:agent:scout', tags: ['project:website'], kind: 'fact', agent: 'scout', source: 'hermes', durable: true, sources: [], state: 'valid', install: 'inst-2', run: 'run-4f2c', promoted_from: null, created_at: T },
  { id: 'mem-7', text: 'Morning summaries go in the website project chat, kept short.', bank: 'hal0:agent:hal0', tags: ['project:website'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', install: null, run: null, promoted_from: null, created_at: T },
  { id: 'mem-8', text: 'This repo uses npm, not pnpm.', bank: 'hal0:agent:hal0', tags: ['topic:repo'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', install: null, run: null, promoted_from: null, created_at: T },
]

const PAGES: KnowledgePageRow[] = [
  { id: 'page-1', mental_model_id: 'mm-1', title: 'How the operator likes to work', bank: 'hal0:shared', state: 'fresh', updated_at: T },
  { id: 'page-2', mental_model_id: 'mm-2', title: 'The 2.0 launch plan', bank: 'hal0:shared', state: 'stale', updated_at: '2026-12-04T09:00:00Z' },
  { id: 'page-3', title: 'This box and its slots', bank: 'hal0:shared', state: 'fresh', updated_at: T },
]

const MODELS: MentalModelRow[] = [
  { id: 'mm-1', name: 'How the operator likes to work', bank: 'hal0:shared', on: true, refreshed_at: T },
  { id: 'mm-2', name: 'The 2.0 launch plan', bank: 'hal0:shared', on: false, refreshed_at: '2026-12-04T09:00:00Z', is_stale: true },
]

/** The long variant: long names, long text, many rows. */
const LONG_BANKS: BankRow[] = [
  {
    id: 'hal0:shared',
    name: 'shared',
    kind: 'shared',
    agent: null,
    consolidation: true,
    memories: 1284,
    last_result: '1284 observations written',
  },
  {
    id: 'hal0:agent:claude-code-with-a-very-long-name',
    name: 'claude-code-with-a-very-long-name',
    kind: 'private',
    agent: 'claude-code-with-a-very-long-name',
    consolidation: false,
    memories: 1,
    last_result: null,
  },
]

const LONG_TEXT =
  'The pricing toggle is a client component, and its prices come from lib/prices.ts, which means the yearly toggle only changes which column is shown and never changes the value itself.'

const LONG_MEMORIES: MemoryItem[] = [
  { id: 'mem-long-1', text: LONG_TEXT, bank: 'hal0:shared', tags: ['project:a-very-long-project-name', 'agent:claude-code-with-a-very-long-name'], kind: 'fact', agent: 'claude-code-with-a-very-long-name', source: 'hermes', durable: true, sources: [], state: 'valid', install: 'inst-long', run: 'run-long', promoted_from: null, created_at: T },
  ...Array.from({ length: 12 }, (_, i) => ({
    id: `mem-long-${i + 2}`,
    text: `Memory number ${i + 2} of the long variant, kept short enough for one line.`,
    bank: 'hal0:shared',
    tags: ['project:website'],
    kind: 'fact' as const,
    agent: 'hal0',
    install: null,
    run: null,
    promoted_from: null,
    created_at: T,
  })),
]

const SLOTS = [
  { name: 'agent', type: 'llm', group: 'chat', device: 'vulkan', state: 'ready', model: 'qwen3-8b', metrics: {} },
  { name: 'code', type: 'llm', group: 'chat', device: 'cuda', state: 'ready', model: 'qwen3-coder-30b', metrics: {} },
  { name: 'fast', type: 'llm', group: 'chat', device: 'vulkan', state: 'ready', model: 'qwen3-4b', metrics: {} },
  { name: 'img', type: 'image', group: 'img', device: 'vulkan', state: 'idle', model: 'flux-dev', metrics: {} },
  { name: 'stt', type: 'transcription', group: 'voice', device: 'cpu', state: 'idle', model: 'whisper-base', metrics: {} },
  { name: 'tts', type: 'tts', group: 'voice', device: 'cpu', state: 'idle', model: 'kokoro-82m', metrics: {} },
  { name: 'embed', type: 'embedding', group: 'embed', device: 'cpu', state: 'idle', model: 'bge-m3', metrics: {} },
  { name: 'rerank', type: 'reranking', group: 'embed', device: 'cpu', state: 'idle', model: 'bge-reranker', metrics: {} },
]

interface Store {
  banks: BankRow[]
  memories: MemoryItem[]
  pages: KnowledgePageRow[]
  models: MentalModelRow[]
  engine: { enabled: boolean; reachable: boolean; version: string }
  slot: string
}

/** Each mock state gets its own copy, so one test never sees another's writes. */
const stores = new WeakMap<MockState, Store>()

function store(state: MockState): Store {
  let s = stores.get(state)
  if (!s) {
    const long = state.variant === 'long'
    const empty = state.variant === 'empty'
    s = {
      banks: empty ? [] : structuredClone(long ? LONG_BANKS : BANKS),
      memories: empty ? [] : structuredClone(long ? LONG_MEMORIES : MEMORIES),
      pages: empty ? [] : structuredClone(PAGES),
      models: empty ? [] : structuredClone(MODELS),
      engine: { enabled: true, reachable: true, version: '1.2.0' },
      slot: 'agent',
    }
    stores.set(state, s)
  }
  return s
}

/** A bank as the engine lists it (see engine-shapes.json). */
const engineBank = (b: BankRow) => ({
  bank_id: b.id,
  name: b.name,
  disposition: { skepticism: 3, literalism: 3, empathy: 3 },
  mission: '',
  fact_count: b.memories,
  last_write_at: T,
})

/** A memory as the engine lists it: the writer rides in an `agent:` tag, the fact type is world, experience or observation. */
const FACT_TYPE: Record<MemoryItem['kind'], string> = { fact: 'world', event: 'experience', learned: 'observation' }
const engineMemory = (m: MemoryItem) => ({
  id: m.id,
  text: m.text,
  context: m.agent,
  date: m.created_at,
  fact_type: FACT_TYPE[m.kind],
  mentioned_at: m.created_at,
  occurred_start: null,
  occurred_end: null,
  entities: '',
  document_id: m.id,
  chunk_id: `${m.id}_0`,
  tags: [
    ...m.tags.filter((t) => !t.startsWith('agent:')),
    ...(m.agent ? [`agent:${m.agent}`] : []),
    ...(m.durable === null ? [] : [`kind:${m.durable ? 'durable' : 'ephemeral'}`]),
    'visibility:private',
  ],
  metadata: m.source ? { source: m.source } : {},
  state: m.state,
  proof_count: 1,
  source_memory_ids: m.sources,
  consolidated_at: m.kind === 'learned' ? null : m.created_at,
  consolidation_failed_at: null,
  edited_at: null,
  invalidated_at: m.state === 'invalidated' ? m.created_at : null,
  invalidation_reason: null,
  updated_at: m.created_at,
})

const ok = (body: unknown) => ({ status: 200, body })
const missing = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const ID = '([^/]+)'
const BANK = '([^/]+)'

export const handlers: MockHandler[] = [
  {
    method: 'GET',
    path: new RegExp('^/api/memory/banks$'),
    reply: (_req, state) => ok({ banks: store(state).banks.map(engineBank), total: store(state).banks.length }),
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/config$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const bank = store(state).banks.find((x) => x.id === id)
      if (!bank) return missing()
      return ok({ bank_id: id, config: { enable_observations: bank.consolidation }, overrides: {} })
    },
  },
  {
    method: 'PATCH',
    path: new RegExp(`^/api/memory/banks/${BANK}/config$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const bank = store(state).banks.find((x) => x.id === id)
      if (!bank) return missing()
      const updates = ((req.body ?? {}) as { updates?: Record<string, unknown> }).updates ?? {}
      if (typeof updates.enable_observations === 'boolean') bank.consolidation = updates.enable_observations
      return ok({ bank_id: id, config: { enable_observations: bank.consolidation }, overrides: {} })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/consolidate$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const bank = store(state).banks.find((x) => x.id === id)
      if (!bank) return missing()
      const promoted = bank.consolidation ? 3 : 0
      const written = bank.consolidation ? 7 : 0
      bank.last_result = promoted ? `${promoted} promoted` : `${written} written`
      return ok({ promoted, written })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const items = store(state).memories.filter((m) => m.bank === id).map(engineMemory)
      return ok({ items, total: items.length, limit: 100, offset: 0 })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/stats$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const bank = store(state).banks.find((x) => x.id === id)
      if (!bank) return missing()
      return ok({
        bank_id: id,
        total_nodes: bank.memories,
        total_links: 0,
        total_observations: 0,
        pending_operations: bank.waiting ?? 0,
        failed_operations: 0,
        pending_consolidation: 0,
        failed_consolidation: bank.failed ?? 0,
        last_consolidated_at: T,
      })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const m = store(state).memories.find((x) => x.id === id)
      return m ? ok(m) : missing()
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const s = store(state)
      const m = s.memories.find((x) => x.id === id)
      if (!m) return missing()
      s.memories = s.memories.filter((x) => x.id !== id)
      return ok({ ok: true })
    },
  },
  {
    method: 'POST',
    path: new RegExp('^/api/memory2/save$'),
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      const s = store(state)
      const item: MemoryItem = {
        id: `mem-${s.memories.length + 1}`,
        text: String(body.text ?? ''),
        bank: body.private === true ? 'hal0:agent:operator' : 'hal0:shared',
        tags: [],
        kind: 'fact',
        agent: 'hal0',
        install: null,
        run: null,
        promoted_from: null,
        created_at: '2026-12-08T12:00:00Z',
      }
      s.memories = [item, ...s.memories]
      return ok(item)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/export$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const rows = store(state).memories.filter((m) => m.bank === id)
      return ok(JSON.stringify({ bank: id, memories: rows }, null, 2))
    },
  },
  {
    method: 'PATCH',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const m = store(state).memories.find((x) => x.id === id)
      if (!m) return missing()
      const body = (req.body ?? {}) as Record<string, unknown>
      if (typeof body.text === 'string') m.text = body.text
      return ok(m)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory2/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const m = store(state).memories.find((x) => x.id === id)
      return m ? ok(m) : missing()
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      return ok(store(state).models.filter((m) => m.bank === id))
    },
  },
  {
    method: 'PATCH',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const m = store(state).models.find((x) => x.id === id)
      if (!m) return missing()
      const body = (req.body ?? {}) as Record<string, unknown>
      if (typeof body.on === 'boolean') m.on = body.on
      if (typeof body.name === 'string') m.name = body.name
      return ok(m)
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const st = store(state)
      st.models = st.models.filter((x) => x.id !== id)
      return ok({})
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/knowledge-base/pages/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const p = store(state).pages.find((x) => x.id === id)
      return p ? ok({ ...p, content: `${p.title}: what the memories in this bank say.` }) : missing()
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models/${ID}/refresh$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[6] ?? '')
      const m = store(state).models.find((x) => x.id === id)
      if (!m) return missing()
      m.refreshed_at = '2026-12-08T12:00:00Z'
      return ok(m)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/knowledge-base/tree$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      return ok({ pages: store(state).pages.filter((p) => p.bank === id) })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/knowledge-base/pages$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const body = (req.body ?? {}) as Record<string, unknown>
      const page: KnowledgePageRow = {
        id: `page-${store(state).pages.length + 1}`,
        title: typeof body.title === 'string' ? body.title : '',
        bank: id,
        state: 'stale',
        updated_at: '2026-12-08T12:00:00Z',
      }
      store(state).pages.push(page)
      return ok(page)
    },
  },
  {
    method: 'GET',
    path: new RegExp('^/api/memory/engine$'),
    reply: (_req, state) => ok({ ...store(state).engine, engine: 'hindsight', banks_total: store(state).banks.length }),
  },
  {
    method: 'GET',
    path: new RegExp('^/api/memory/graph/status$'),
    reply: (_req, state) => ok({ extraction_slot: store(state).slot, available_slots: ['agent', 'code', 'fast'] }),
  },
  {
    method: 'PUT',
    path: new RegExp('^/api/memory/graph$'),
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      if (typeof body.extraction_slot === 'string') store(state).slot = body.extraction_slot
      return ok({ extraction_slot: store(state).slot })
    },
  },
  {
    method: 'POST',
    path: new RegExp('^/api/services/[^/]+/action$'),
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      const action = String(body.action ?? '')
      const engine = store(state).engine
      if (action === 'stop') {
        engine.enabled = false
        engine.reachable = false
      }
      if (action === 'start') {
        engine.enabled = true
        engine.reachable = true
      }
      return ok({ action, engine })
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const s = store(state)
      s.memories = s.memories.filter((m) => m.bank !== id)
      const bank = s.banks.find((x) => x.id === id)
      if (bank) bank.memories = 0
      return ok({ ok: true })
    },
  },
  {
    method: 'GET',
    path: new RegExp('^/api/slots$'),
    reply: () => ok(SLOTS),
  },
]

/** The long variant serves the same routes; the rows are longer and there are more of them. */
export const long: MockHandler[] = handlers
