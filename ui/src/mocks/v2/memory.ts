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
  failed_consolidation?: number
  mission?: string
}

/** A mental model as the engine answers it (MentalModelResponse): see engine-shapes.json. */
interface MentalModelRow {
  id: string
  bank_id: string
  name: string
  source_query: string
  content: string
  tags: string[]
  max_tokens: number
  trigger: { refresh_after_consolidation: boolean }
  is_stale: boolean
  is_page: boolean
  created_at: string
  last_refreshed_at: string
  last_memory_seen_at: string
  last_refresh_failed_at: string | null
  last_full_refreshed_at: string
  /** Only on the one-model read (detail=full). */
  reflect_response?: { text: string; based_on: { world: { id: string }[] } }
}

/** A directive as the engine answers it (DirectiveResponse). */
interface DirectiveRow {
  id: string
  bank_id: string
  name: string
  content: string
  priority: number
  is_active: boolean
  tags: string[]
  created_at: string
  updated_at: string
}

const T = '2026-12-08T09:00:00Z'

const BANKS: BankRow[] = [
  { id: 'hal0:shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 128, last_result: '7 written' },
  { id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 34, last_result: null },
  { id: 'hal0:agent:builder', name: 'builder', kind: 'private', agent: 'builder', consolidation: true, memories: 12, last_result: '3 promoted' },
  { id: 'hal0:agent:scout', name: 'scout', kind: 'private', agent: 'scout', consolidation: false, memories: 5, last_result: null },
]

const MEMORIES: MemoryItem[] = [
  { id: 'mem-1', text: 'The site deploys from the main branch.', bank: 'hal0:shared', tags: ['project:website', 'plan:pricing'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-2', text: 'Prices come from lib/prices.ts; the yearly toggle only changes which column is shown.', bank: 'hal0:shared', tags: ['project:website', 'agent:builder'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', entities: ['lib/prices.ts'], created_at: T },
  { id: 'mem-3', text: 'The copy matched the plan. The yearly price is two months free.', bank: 'hal0:shared', tags: ['project:website', 'agent:scout'], kind: 'event', agent: 'scout', source: 'hermes', durable: false, sources: [], state: 'valid', entities: ['yearly price'], created_at: '2026-12-07T15:20:00Z' },
  { id: 'mem-4', text: 'The pricing toggle is a client component, and its prices come from lib/prices.ts.', bank: 'hal0:shared', tags: ['project:website', 'agent:builder'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-5', text: 'The pricing toggle is a client component, and its prices come from lib/prices.ts.', bank: 'hal0:agent:builder', tags: ['project:website'], kind: 'fact', agent: 'builder', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-6', text: 'Playwright runs headless here. The toggle test waits for the price text to change before it checks.', bank: 'hal0:agent:scout', tags: ['project:website'], kind: 'fact', agent: 'scout', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-7', text: 'Morning summaries go in the website project chat, kept short.', bank: 'hal0:agent:hal0', tags: ['project:website', 'decision'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-8', text: 'This repo uses npm, not pnpm.', bank: 'hal0:agent:hal0', tags: ['topic:repo'], kind: 'fact', agent: 'hal0', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  { id: 'mem-9', text: 'Pricing work on the website keeps coming back to lib/prices.ts: the toggle reads from it and the copy quotes it.', bank: 'hal0:shared', tags: ['project:website'], kind: 'learned', agent: '', source: '', durable: null, sources: ['mem-2', 'mem-4'], state: 'valid', entities: ['lib/prices.ts', 'pricing toggle'], created_at: '2026-12-08T10:00:00Z' },
  { id: 'mem-10', text: 'The yearly price is three months free.', bank: 'hal0:shared', tags: ['project:website', 'agent:scout'], kind: 'fact', agent: 'scout', source: 'hermes', durable: true, sources: [], state: 'invalidated', created_at: '2026-12-06T09:00:00Z' },
]

/** The fields every model row carries that the screens do not read. */
const MODEL_REST = { max_tokens: 2048, trigger: { refresh_after_consolidation: true }, is_page: false, created_at: '2026-12-01T09:00:00Z', last_memory_seen_at: T, last_full_refreshed_at: T }

const basedOn = (n: number) => ({ world: Array.from({ length: n }, (_, i) => ({ id: `f${i}` })) })

const MODELS: MentalModelRow[] = [
  {
    id: 'mm-1', bank_id: 'hal0:shared', name: 'How the operator likes to work', source_query: 'How does the operator like to work and be answered?',
    content: 'Short replies. Icons with a hover tip instead of long labels.\nA clickable prototype is reviewed before any product code is written, and related prototypes are approved together.\nNames of things follow the operator\'s own wording: slot, model, agent, shared bank, private bank.',
    tags: [], ...MODEL_REST, is_stale: false, last_refreshed_at: T, last_refresh_failed_at: null, reflect_response: { text: '', based_on: basedOn(23) },
  },
  {
    id: 'mm-2', bank_id: 'hal0:shared', name: 'The 2.0 launch plan', source_query: 'What is the plan and the current state of the 2.0 launch?',
    content: 'The launch is tracked in launch.md. Release notes are written for people new to hal0.\nThe banner is ready. Prototypes for Chat, Agents, and Slots and models are approved.',
    tags: [], ...MODEL_REST, is_stale: true, last_refreshed_at: '2026-12-04T09:00:00Z', last_refresh_failed_at: null, reflect_response: { text: '', based_on: basedOn(41) },
  },
  {
    id: 'mm-3', bank_id: 'hal0:shared', name: 'This box and its slots', source_query: 'What hardware is in this box and what does each slot run?',
    content: 'One integrated GPU with unified memory.\nSlot agent answers chats, slot code serves builder, slot fast serves scout, slot img makes images, and stt and tts handle voice.',
    tags: [], ...MODEL_REST, is_stale: false, last_refreshed_at: '2026-12-07T09:00:00Z', last_refresh_failed_at: null, reflect_response: { text: '', based_on: basedOn(17) },
  },
  {
    id: 'mm-4', bank_id: 'hal0:agent:builder', name: 'How I check my work', source_query: 'What do I check before I report a prototype as done?',
    content: 'Run the check script at desktop and phone widths. No console errors, no network requests, nothing wider than the screen.',
    tags: [], ...MODEL_REST, is_stale: false, last_refreshed_at: '2026-12-06T09:00:00Z', last_refresh_failed_at: null, reflect_response: { text: '', based_on: basedOn(9) },
  },
]

const DIRECTIVES: DirectiveRow[] = [
  { id: 'dr-1', bank_id: 'hal0:shared', name: 'Never store secrets', content: 'Never store keys, passwords or tokens.', priority: 10, is_active: true, tags: [], created_at: T, updated_at: T },
  { id: 'dr-2', bank_id: 'hal0:shared', name: 'Tag by project', content: 'Tag every memory from a project chat with its project.', priority: 10, is_active: true, tags: [], created_at: T, updated_at: T },
  { id: 'dr-3', bank_id: 'hal0:shared', name: 'Full dates', content: 'Write dates in full. Never store "yesterday" or "last week".', priority: 0, is_active: true, tags: [], created_at: T, updated_at: T },
  { id: 'dr-4', bank_id: 'hal0:shared', name: 'Operator wording', content: "Use the operator's wording for the names of things.", priority: 0, is_active: false, tags: [], created_at: T, updated_at: T },
  { id: 'dr-5', bank_id: 'hal0:agent:builder', name: 'Record the reason', content: 'Record the reason with every design choice.', priority: 0, is_active: true, tags: [], created_at: T, updated_at: T },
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
  { id: 'mem-long-1', text: LONG_TEXT, bank: 'hal0:shared', tags: ['project:a-very-long-project-name', 'agent:claude-code-with-a-very-long-name'], kind: 'fact', agent: 'claude-code-with-a-very-long-name', source: 'hermes', durable: true, sources: [], state: 'valid', created_at: T },
  ...Array.from({ length: 12 }, (_, i) => ({
    id: `mem-long-${i + 2}`,
    text: `Memory number ${i + 2} of the long variant, kept short enough for one line.`,
    bank: 'hal0:shared',
    tags: ['project:website'],
    kind: 'fact' as const,
    agent: 'hal0',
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

/** One operation as the engine lists it (OperationResponse). */
interface OperationRow {
  id: string
  bank: string
  task_type: string
  status: 'pending' | 'processing' | 'completed' | 'failed' | 'cancelled'
  created_at: string
  updated_at: string | null
  error_message: string | null
  retry_count: number
  next_retry_at: string | null
  document_id: string | null
  mental_model_id: string | null
}

/** Why storing is failing, as the health route's extraction step reports it. A test sets it. */
export interface MockExtractionCause {
  reason_code: 'extraction_slot_unresolved' | 'extraction_llm_unreachable' | 'extraction_recent_failures'
  slot: string
  failures: number
  top_errors: { message: string; count: number }[]
}

interface Store {
  operations: OperationRow[]
  cause: MockExtractionCause | null
  banks: BankRow[]
  memories: MemoryItem[]
  models: MentalModelRow[]
  directives: DirectiveRow[]
  engine: { enabled: boolean; reachable: boolean; version: string }
  slot: string
}

const op = (id: string, bank: string, task_type: string, status: OperationRow['status'], created_at: string, rest: Partial<OperationRow> = {}): OperationRow => ({
  id, bank, task_type, status, created_at, updated_at: status === 'completed' ? created_at : null, error_message: null, retry_count: 0, next_retry_at: null, document_id: null, mental_model_id: null, ...rest,
})

const OPERATIONS: OperationRow[] = [
  op('op-1', 'hal0:shared', 'consolidation', 'processing', '2026-12-08T11:50:00Z'),
  op('op-2', 'hal0:shared', 'retain', 'pending', '2026-12-08T11:40:00Z', { document_id: 'doc-7f3a91c2d4' }),
  op('op-3', 'hal0:agent:builder', 'refresh_mental_model', 'completed', '2026-12-08T10:30:00Z', { mental_model_id: 'mm-4' }),
  op('op-4', 'hal0:shared', 'retain', 'completed', '2026-12-08T10:00:00Z', { document_id: 'doc-11ab22cd33' }),
  op('op-5', 'hal0:agent:hal0', 'batch_retain', 'completed', '2026-12-08T09:30:00Z'),
]

/** The operations of one mock state, so a test can add a failed one. */
export const mockOperations = (state: MockState): OperationRow[] => store(state).operations

/** Set why storing is failing; the health answer then carries the step and the engine's message. */
export const mockExtractionCause = (state: MockState, cause: MockExtractionCause | null): void => {
  store(state).cause = cause
}

/** Each mock state gets its own copy, so one test never sees another's writes. */
const stores = new WeakMap<MockState, Store>()

function store(state: MockState): Store {
  let s = stores.get(state)
  if (!s) {
    const long = state.variant === 'long'
    const empty = state.variant === 'empty'
    s = {
      operations: empty ? [] : structuredClone(OPERATIONS),
      cause: null,
      banks: empty ? [] : structuredClone(long ? LONG_BANKS : BANKS),
      memories: empty ? [] : structuredClone(long ? LONG_MEMORIES : MEMORIES),
      models: empty ? [] : structuredClone(MODELS),
      directives: empty ? [] : structuredClone(DIRECTIVES),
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
  mission: b.mission ?? '',
  fact_count: b.memories,
  last_write_at: T,
})

/** The document a memory was extracted from: one per writer, and none for a summary consolidation wrote. */
const documentOf = (m: MemoryItem): string => (m.kind === 'learned' ? '' : `doc-${m.agent || 'chat'}`)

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
  entities: m.entities?.join(', ') ?? '',
  document_id: documentOf(m),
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

/** How many memories of each engine fact type a list holds. */
const kindTally = (rows: MemoryItem[]) => ({
  world: rows.filter((m) => m.kind === 'fact').length,
  experience: rows.filter((m) => m.kind === 'event').length,
  observation: rows.filter((m) => m.kind === 'learned').length,
})
/** The shared bank's knowledge pages: one folder, two pages. A page is written from a mental model. */
const KB_TREE = [
  {
    id: 'kb-guides', kind: 'folder', name: 'Guides', parent_id: null, description: null, tags: [], managed: true, mental_model_id: null, timestamp: null, trigger: null, is_stale: false, last_refresh_failed_at: null,
    children: [
      { id: 'kb-setup', kind: 'page', name: 'Setup notes', parent_id: 'kb-guides', children: [], description: 'How is this box set up?', tags: [], managed: true, mental_model_id: 'mm-kb-setup', timestamp: T, trigger: null, is_stale: false, last_refresh_failed_at: null },
      { id: 'kb-habits', kind: 'page', name: 'Working habits', parent_id: 'kb-guides', children: [], description: 'How does the operator like to work?', tags: [], managed: true, mental_model_id: 'mm-kb-habits', timestamp: T, trigger: null, is_stale: true, last_refresh_failed_at: null },
    ],
  },
]

const KB_PAGES: Record<string, { name: string; body: string }> = {
  'kb-setup': { name: 'Setup notes', body: '## Setup\n\nThe box runs **three** slots.\n\n- chat\n- code\n- embed\n\nSee [the docs](https://example.com/docs).' },
  'kb-habits': { name: 'Working habits', body: '' },
}

const ok = (body: unknown) => ({ status: 200, body })
const badRequest = (message: string) => ({ status: 400, body: { error: { code: 'request.bad', message } } })
const missing = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const ID = '([^/]+)'
const BANK = '([^/]+)'

export const handlers: MockHandler[] = [
  {
    method: 'POST',
    path: /^\/api\/memory\/graph\/retry$/,
    reply: () => ok({ queued: 0, skipped: 0, banks: {} }),
  },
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
      if (typeof updates.reflect_mission === 'string') bank.mission = updates.reflect_mission
      return ok({ bank_id: id, config: { enable_observations: bank.consolidation }, overrides: {} })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/consolidation/recover$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const bank = store(state).banks.find((x) => x.id === id)
      if (!bank) return missing()
      const reset = bank.failed_consolidation ?? 0
      bank.failed_consolidation = 0
      return ok({ reset })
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
      const all = store(state).memories.filter((m) => m.bank === id).map(engineMemory)
      const limit = Number(req.url.searchParams.get('limit') ?? 100)
      const offset = Number(req.url.searchParams.get('offset') ?? 0)
      return ok({ items: all.slice(offset, offset + limit), total: all.length, limit, offset })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/operations$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      if (!store(state).banks.some((x) => x.id === id)) return missing()
      const status = req.url.searchParams.get('status')
      const limit = Number(req.url.searchParams.get('limit') ?? 20)
      const offset = Number(req.url.searchParams.get('offset') ?? 0)
      const all = store(state)
        .operations.filter((o) => o.bank === id && (!status || o.status === status))
        .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
      return ok({
        bank_id: id,
        total: all.length,
        limit,
        offset,
        operations: all.slice(offset, offset + limit).map(({ bank: _b, ...row }) => ({ ...row, operation_id: row.id, operation_type: row.task_type, items_count: 1 })),
      })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/operations/${ID}/retry$`),
    reply: (req, state) => {
      const parts = req.url.pathname.split('/')
      const row = store(state).operations.find((o) => o.bank === decodeURIComponent(parts[4] ?? '') && o.id === decodeURIComponent(parts[6] ?? ''))
      if (!row || row.status !== 'failed') return { status: 409, body: { error: { code: 'conflict', message: 'Only a failed operation can be retried.' } } }
      row.status = 'pending'
      row.error_message = null
      row.retry_count += 1
      return ok({ success: true })
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/operations/${ID}/delete$`),
    reply: (req, state) => {
      const parts = req.url.pathname.split('/')
      const s = store(state)
      const at = s.operations.findIndex((o) => o.bank === decodeURIComponent(parts[4] ?? '') && o.id === decodeURIComponent(parts[6] ?? ''))
      if (at < 0) return missing()
      s.operations.splice(at, 1)
      return ok({ success: true })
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
        total_links: bank.memories * 2,
        total_documents: new Set(store(state).memories.filter((m) => m.bank === id).map(documentOf).filter(Boolean)).size,
        nodes_by_fact_type: kindTally(store(state).memories.filter((m) => m.bank === id)),
        links_by_link_type: { entity: 0, semantic: 0, temporal: 0 },
        total_observations: 0,
        pending_operations: bank.waiting ?? 0,
        failed_operations: store(state).operations.filter((o) => o.bank === id && o.status === 'failed').length,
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
    // The box has no DELETE on one memory (it answers 405); a delete goes through POST /api/memory/delete.
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories/${ID}$`),
    reply: () => ({ status: 405, body: { detail: 'Method Not Allowed' } }),
  },
  {
    // memory2.py:193 wants an AGENT caller; the dashboard's operator is refused.
    method: 'POST',
    path: new RegExp('^/api/memory2/save$'),
    reply: () => ({ status: 403, body: { error: { code: 'auth.forbidden', message: 'This route takes an agent key.' } } }),
  },
  {
    // src/hal0/api/routes/memory.py:1444. `dataset` is a namespace (shared, private:<agent>), not a bank id;
    // `source` is stamped by the server and refused in a body.
    method: 'POST',
    path: new RegExp('^/api/memory/add$'),
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      if (typeof body.text !== 'string' || !body.text) return badRequest("memory_add requires 'text' (non-empty string)")
      if ('source' in body) return badRequest("memory_add 'source' is server-injected from X-hal0-Agent and cannot be supplied")
      const dataset = body.dataset === undefined || body.dataset === null || body.dataset === '' ? 'shared' : body.dataset
      if (dataset !== 'shared') return badRequest(`unknown namespace ${JSON.stringify(dataset)}; writes accept 'shared' (private goes through the private-mode toggle)`)
      const s = store(state)
      const item: MemoryItem = {
        id: `mem-${s.memories.length + 1}`,
        text: body.text,
        bank: 'hal0:shared',
        tags: Array.isArray(body.tags) ? (body.tags as string[]) : [],
        kind: 'fact',
        agent: 'operator',
        created_at: '2026-12-08T12:00:00Z',
      }
      s.memories = [item, ...s.memories]
      return ok({ id: item.id, timestamp: item.created_at })
    },
  },
  {
    // src/hal0/api/routes/memory.py:2033: `{ids, dataset?}` answers `{deleted}`.
    method: 'POST',
    path: new RegExp('^/api/memory/delete$'),
    reply: (req, state) => {
      const body = (req.body ?? {}) as Record<string, unknown>
      if (!Array.isArray(body.ids) || body.ids.length === 0) return badRequest("memory_delete requires 'ids' (non-empty list)")
      const dataset = body.dataset
      // The operator names shared memory or one agent's bank; the closed set refuses the rest.
      if (typeof dataset === 'string' && dataset.startsWith('private:')) {
        return badRequest('non-private callers cannot address the private namespace by name; send X-hal0-Private: 1 (REST) or private=true (MCP) instead')
      }
      if (typeof dataset === 'string' && dataset !== '' && dataset !== 'shared' && dataset !== 'hal0:shared' && !/^hal0:agent:[a-z][a-z0-9-]{0,31}$/.test(dataset)) {
        return badRequest(`unknown namespace '${dataset}'; writes accept 'shared' (private goes through the private-mode toggle)`)
      }
      const s = store(state)
      const ids = body.ids.map(String)
      const before = s.memories.length
      // The engine deletes documents: the facts that share one go together.
      const docs = new Set(s.memories.filter((x) => ids.includes(x.id)).map((x) => x.document_id).filter(Boolean))
      s.memories = s.memories.filter((x) => !ids.includes(x.id) && !(x.document_id && docs.has(x.document_id)))
      return ok({ deleted: before - s.memories.length })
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
      // The engine takes `valid` or `invalidated`; anything else is refused.
      if (body.state !== undefined) {
        if (body.state !== 'valid' && body.state !== 'invalidated') {
          return { status: 400, body: { error: { code: 'bad_request', message: "state must be 'valid' or 'invalidated'." } } }
        }
        m.state = body.state
      }
      return ok(m)
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/recall$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const q = String(((req.body ?? {}) as Record<string, unknown>).query ?? '').toLowerCase()
      const words = q.split(/\s+/).filter(Boolean)
      // The engine ranks by meaning; the mock ranks by how many of the words a memory holds.
      const scored = store(state)
        .memories.filter((m) => m.bank === id && m.state !== 'invalidated')
        .map((m) => ({ m, n: words.filter((w) => `${m.text} ${m.entities?.join(' ') ?? ''}`.toLowerCase().includes(w)).length }))
        .filter((x) => x.n > 0)
        .sort((a, b) => b.n - a.n)
      return ok({
        results: scored.map(({ m }) => ({
          id: m.id,
          text: m.text,
          type: FACT_TYPE[m.kind],
          entities: m.entities ?? [],
          context: m.agent,
          mentioned_at: m.created_at,
          tags: engineMemory(m).tags,
          metadata: m.source ? { source: m.source } : {},
        })),
      })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/memories/${ID}/history$`),
    reply: (req, state) => {
      const parts = req.url.pathname.split('/')
      const m = store(state).memories.find((x) => x.id === decodeURIComponent(parts[6] ?? ''))
      if (!m) return missing()
      // The engine keeps a history for observations only; a fact or event answers an empty list.
      if (m.kind !== 'learned') return ok([])
      return ok([
        {
          previous_text: 'Pricing work keeps coming back to lib/prices.ts.',
          previous_tags: ['project:website'],
          previous_occurred_start: null,
          previous_occurred_end: null,
          previous_mentioned_at: '2026-12-07T10:00:00Z',
          changed_at: m.created_at,
          new_source_memory_ids: m.sources ?? [],
          source_facts: [],
        },
      ])
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/graph/subgraph$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const rows = store(state).memories.filter((m) => m.bank === id)
      const node = (m: MemoryItem) => ({ data: { id: m.id, label: m.text.slice(0, 30), text: m.text, date: m.created_at, context: m.agent, entities: m.entities?.join(', ') || 'None', color: ['#', '90caf9'].join('') } })
      const edge = (a: MemoryItem, b: MemoryItem, linkType: string, entityName = '') => ({
        data: { id: `${a.id}-${b.id}-${linkType}`, source: a.id, target: b.id, linkType, weight: 1, entityName },
      })
      const edges: ReturnType<typeof edge>[] = []
      rows.forEach((a, i) => {
        const next = rows[i + 1]
        if (next) edges.push(edge(a, next, 'temporal'))
        rows.slice(i + 1).forEach((b) => {
          const shared = (a.entities ?? []).find((e) => (b.entities ?? []).includes(e))
          if (shared) edges.push(edge(a, b, 'entity', shared))
          else if (a.tags.includes('project:website') && b.tags.includes('project:website') && a.kind === b.kind) edges.push(edge(a, b, 'semantic'))
        })
        for (const s of a.sources ?? []) {
          const src = rows.find((r) => r.id === s)
          if (src) edges.push(edge(src, a, 'caused_by'))
        }
      })
      return ok({
        nodes: rows.map(node),
        edges,
        total_edges: edges.length,
        total_units: rows.length,
        returned_nodes: rows.length,
        returned_edges: edges.length,
        truncated: false,
        mode: 'top',
        center: null,
      })
    },
  },
  {
    // Copies a private memory to the shared bank and leaves the original (memory2.py promote_memory).
    method: 'POST',
    path: new RegExp(`^/api/memory2/${ID}/promote$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').slice(-2, -1)[0] ?? '')
      const s = store(state)
      const src = s.memories.find((x) => x.id === id)
      if (!src) return missing()
      if (!src.bank.startsWith('hal0:agent:')) return { status: 409, body: { error: { code: 'memory.already_shared', message: 'that memory is already in the shared bank' } } }
      const copyId = `promoted:${id}`
      const already = s.memories.some((x) => x.id === copyId)
      if (!already) {
        s.memories = [{ ...src, id: copyId, bank: 'hal0:shared', tags: [...src.tags, `promoted-from:${id}`] }, ...s.memories]
      }
      return ok({ id: copyId, bank: 'hal0:shared', from: id, from_bank: src.bank, already_promoted: already, promoted_by: 'operator' })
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
    // The engine's document tree (KnowledgeTreeResponse): only the shared bank holds pages.
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/knowledge-base/tree$`),
    reply: (req) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      return ok({ roots: id === 'hal0:shared' ? structuredClone(KB_TREE) : [] })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/knowledge-base/pages/${ID}$`),
    reply: (req) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const page = KB_PAGES[id]
      return page ? ok({ id, name: page.name, body: page.body }) : missing()
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      // The list leaves `reflect_response` out unless detail=full, as the engine does.
      const items = store(state).models.filter((m) => m.bank_id === id).map(({ reflect_response: _r, ...m }) => m)
      return ok({ items })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const body = (req.body ?? {}) as Record<string, unknown>
      const st = store(state)
      const m: MentalModelRow = {
        id: `mm-${st.models.length + 10}`, bank_id: id, name: String(body.name ?? ''), source_query: String(body.source_query ?? ''),
        content: '', tags: [], ...MODEL_REST, is_stale: false, last_refreshed_at: '2026-12-08T12:00:00Z', last_refresh_failed_at: null,
      }
      st.models.push(m)
      return ok({ operation_id: `op-${m.id}`, mental_model_id: m.id })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const m = store(state).models.find((x) => x.id === id)
      return m ? ok(m) : missing()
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
      if (typeof body.name === 'string') m.name = body.name
      if (typeof body.source_query === 'string') m.source_query = body.source_query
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
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/mental-models/${ID}/refresh$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[6] ?? '')
      const m = store(state).models.find((x) => x.id === id)
      if (!m) return missing()
      m.last_refreshed_at = '2026-12-08T12:00:00Z'
      m.is_stale = false
      m.last_refresh_failed_at = null
      return ok({ operation_id: `op-refresh-${m.id}`, status: 'queued' })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/directives$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const items = store(state).directives.filter((d) => d.bank_id === id)
      return ok({ items, total: items.length })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/directives$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const body = (req.body ?? {}) as Record<string, unknown>
      const st = store(state)
      const d: DirectiveRow = {
        id: `dr-${st.directives.length + 10}`, bank_id: id, name: String(body.name ?? ''), content: String(body.content ?? ''),
        priority: typeof body.priority === 'number' ? body.priority : 0, is_active: body.is_active !== false, tags: [], created_at: T, updated_at: T,
      }
      st.directives.push(d)
      return ok(d)
    },
  },
  {
    method: 'PATCH',
    path: new RegExp(`^/api/memory/banks/${BANK}/directives/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const d = store(state).directives.find((x) => x.id === id)
      if (!d) return missing()
      const body = (req.body ?? {}) as Record<string, unknown>
      if (typeof body.name === 'string') d.name = body.name
      if (typeof body.content === 'string') d.content = body.content
      if (typeof body.priority === 'number') d.priority = body.priority
      if (typeof body.is_active === 'boolean') d.is_active = body.is_active
      return ok(d)
    },
  },
  {
    method: 'DELETE',
    path: new RegExp(`^/api/memory/banks/${BANK}/directives/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/').pop() ?? '')
      const st = store(state)
      st.directives = st.directives.filter((x) => x.id !== id)
      return ok({})
    },
  },
  {
    method: 'GET',
    path: new RegExp('^/api/memory/refresh-policy$'),
    reply: () =>
      ok({
        running: true,
        last_report: { deferred: null, dry_run: false, finished_at: null, ok: true, started_at: 1796720000, trigger: { refresh_after_consolidation: true }, policy: { pages: 'after_consolidation', schedule: '0 4 * * *', min_interval_s: 3600, consolidation: 'on', consolidation_schedule: '0 3 * * *' }, banks: [] },
        consolidation: null,
        notes: [],
      }),
  },
  {
    method: 'GET',
    path: new RegExp('^/api/memory/engine$'),
    reply: (_req, state) => ok({ ...store(state).engine, engine: 'hindsight', banks_total: store(state).banks.length }),
  },
  {
    method: 'GET',
    path: new RegExp('^/api/memory/graph/status$'),
    reply: (_req, state) => ok({ extraction_slot: store(state).slot, available_slots: ['agent', 'code', 'fast'], served_by: store(state).slot }),
  },
  {
    // The shape of GET /api/memory/health on a healthy box (tests/api/test_memory_health_route.py): every step clear.
    method: 'GET',
    path: new RegExp('^/api/memory/health$'),
    reply: (_req, state) => {
      const st = store(state)
      const up = st.engine.enabled && st.engine.reachable
      const banks = st.banks
      const sections = up
        ? {
            extraction: { slot: st.slot, mode: 'dedicated', slot_resolves: true, llm_reachable: true, concurrency: 2, failures_6h: 0, top_errors: [] },
            embedder: {
              recorded: { provider: 'local', model: 'hindsight-ai/hs-embed-1' },
              configured: { provider: 'local', model: 'hindsight-ai/hs-embed-1' },
              mixed: false,
              needs_switch: false,
              conflict: null,
              informational: false,
            },
            queue: { waiting: 0, failed: 0, oldest_waiting_s: null, oldest_waiting_any_s: null, consolidation_pending: 0, consolidation_failed: 0, by_bank: [], truncated: false },
            knowledge: { pages: 0, pages_stale: 0, models: st.models.length, models_stale: 0, refresh_failed: 0, last_success_at: T },
            banks: { layout: 'two_bank', total: banks.length, facts: banks.reduce((n, b) => n + b.memories, 0), retired: 0, list: banks.map((b) => ({ bank_id: b.id, facts: b.memories, documents: 0, retired: false, role: b.kind })) },
          }
        : { extraction: null, embedder: null, queue: null, knowledge: null, banks: null }
      const clear = (id: string) => ({ id, state: 'clear', waits_on: null, reason_code: null, figures: {} })
      // A test can set why storing fails; the extraction step then waits and the queue counts the failed operations.
      const cause = st.cause
      const byBank = st.banks.map((b) => ({
        bank_id: b.id,
        waiting: st.operations.filter((o) => o.bank === b.id && o.status === 'pending').length,
        failed: st.operations.filter((o) => o.bank === b.id && o.status === 'failed').length,
        oldest_waiting_s: null,
      }))
      if (up) {
        sections.queue = { waiting: byBank.reduce((n, b) => n + b.waiting, 0), failed: byBank.reduce((n, b) => n + b.failed, 0), oldest_waiting_s: null, oldest_waiting_any_s: null, consolidation_pending: 0, consolidation_failed: 0, by_bank: byBank, truncated: false } as never
        if (cause) sections.extraction = { ...sections.extraction, slot: cause.slot, llm_reachable: false, failures_6h: cause.failures, top_errors: cause.top_errors } as never
      }
      return ok({
        enabled: true,
        verdict: cause ? 'broken' : up ? 'clear' : 'unreachable',
        checked_at: new Date().toISOString(),
        partial: [],
        engine: { reachable: up, version: up ? st.engine.version : null },
        ...sections,
        writes: null,
        steps: cause ? [{ id: 'extraction', state: 'current', waits_on: null, reason_code: cause.reason_code, figures: {} }] : up ? ['engine', 'extraction', 'queue', 'embedder', 'knowledge'].map(clear) : [{ id: 'engine', state: 'current', waits_on: null, reason_code: 'engine_unreachable', figures: { reachable: false } }],
      })
    },
  },
  {
    // The shape of get_models in memory_lanes.py, as recorded in engine-shapes.json. Decision model off and not installed, as on a new box.
    method: 'GET',
    path: new RegExp('^/api/memory/models$'),
    reply: () =>
      ok({
        embeddings: {
          provider: 'local',
          model: 'hindsight-ai/hs-embed-1',
          recorded: 'hindsight-ai/hs-embed-1',
          recorded_provider: 'local',
          configured: 'hindsight-ai/hs-embed-1',
          configured_provider: 'local',
          mixed: false,
          needs_switch: false,
          source: 'record',
          recorded_at: null,
          effective: null,
          conflict: null,
          record_error: null,
          store_unavailable: null,
        },
        reranker: {
          provider: 'local',
          model: 'hindsight-ai/hs-rerank-1',
          max_candidates: 60,
          max_candidates_low: null,
          max_candidates_mid: null,
          max_candidates_high: null,
          local_max_concurrent: null,
          local_batch_size: null,
          local_timeout_s: null,
          base_url: null,
          api_model: null,
          timeout_s: null,
        },
        decision: { enabled: false, provider: 'local', model: 'hs-decision-1', reachable: false, installed: false, install_state: 'not-installed', unit_active: null },
      }),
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
    path: new RegExp(`^/api/memory/banks/${BANK}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const s = store(state)
      if (!s.banks.some((x) => x.id === id)) return missing()
      // The route wants the bank id echoed back; without it nothing is deleted.
      if (req.url.searchParams.get('confirm') !== id) {
        return { status: 400, body: { error: { code: 'memory.confirm_required', message: `confirm=${id} required to delete bank ${id}` } } }
      }
      s.banks = s.banks.filter((x) => x.id !== id)
      s.memories = s.memories.filter((m) => m.bank !== id)
      return ok({ success: true })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/stats/timeseries$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const rows = store(state).memories.filter((m) => m.bank === id)
      // Thirty days ending on the newest memory of the bank; each bucket counts the memories written that day.
      const end = Math.max(0, ...rows.map((m) => Date.parse(m.created_at)).filter(Number.isFinite))
      const day = 86_400_000
      const last = Math.floor(end / day)
      const buckets = Array.from({ length: 30 }, (_, i) => {
        const d = last - 29 + i
        const on = rows.filter((m) => Math.floor(Date.parse(m.created_at) / day) === d)
        return { time: new Date(d * day).toISOString(), ...kindTally(on) }
      })
      return ok({ bucket_size: 'day', buckets })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/documents$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const counts = new Map<string, number>()
      for (const m of store(state).memories.filter((x) => x.bank === id)) {
        const d = documentOf(m)
        if (d) counts.set(d, (counts.get(d) ?? 0) + 1)
      }
      const items = [...counts].map(([docId, n]) => ({ id: docId, created_at: T, memory_unit_count: n, tags: [] }))
      return ok({ items, total: items.length })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/tags$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const counts = new Map<string, number>()
      for (const m of store(state).memories.filter((x) => x.bank === id)) for (const t of engineMemory(m).tags) counts.set(t, (counts.get(t) ?? 0) + 1)
      return ok({ items: [...counts].map(([tag, count]) => ({ tag, count })), total: counts.size })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/documents/${ID}/reprocess$`),
    reply: () => ok({ operation_id: 'op-reprocess', status: 'queued' }),
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/memory/banks/${BANK}/reflect$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const query = String(((req.body ?? {}) as Record<string, unknown>).query ?? '')
      if (!store(state).banks.some((x) => x.id === id)) return missing()
      if (!query) return { status: 422, body: { error: { code: 'validation_error', message: 'query: required' } } }
      return ok({ text: `From ${id}: ${query}`, based_on: { world: [], experience: [], observation: [] } })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/memory/banks/${BANK}/units$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[4] ?? '')
      const q = req.url.searchParams
      const types = (q.get('type') ?? '').split(',').filter(Boolean)
      const tags = (q.get('tags') ?? '').split(',').filter(Boolean)
      const from = q.get('from')
      const to = q.get('to')
      const doc = q.get('document_id')
      // Like the real route: the types, tags, window and document narrow the whole bank, then sort and page.
      const rows = store(state)
        .memories.filter((m) => m.bank === id)
        .filter((m) => types.length === 0 || types.includes(FACT_TYPE[m.kind]))
        .filter((m) => tags.length === 0 || tags.some((t) => m.tags.includes(t)))
        .filter((m) => !doc || documentOf(m) === doc)
        .filter((m) => !(from || to) || m.created_at !== '')
        .filter((m) => !from || m.created_at >= from)
        .filter((m) => !to || m.created_at.slice(0, to.length) <= to)
      // The mock counts a memory's links as the memories it has sources for or is a source of.
      const all = store(state).memories.filter((m) => m.bank === id)
      const degree = (m: MemoryItem) => (m.sources?.length ?? 0) + all.filter((x) => x.sources?.includes(m.id)).length
      const newest = (a: MemoryItem, b: MemoryItem) => Date.parse(b.created_at) - Date.parse(a.created_at) || 0
      const ordered = [...rows].sort(q.get('sort') === 'salience' ? (a, b) => degree(b) - degree(a) || newest(a, b) : newest)
      const limit = Number(q.get('limit') ?? 20)
      const offset = Number(q.get('offset') ?? 0)
      const items = ordered.slice(offset, offset + limit).map((m) => ({ ...engineMemory(m), salience: degree(m) }))
      return ok({ items, total_matched: ordered.length, next_offset: offset + limit < ordered.length ? offset + limit : null, truncated: false })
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
