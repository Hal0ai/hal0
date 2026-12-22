// Memory-area API adapter.
//
// The 2.0 route table (ui/src/api/v2/endpoints.ts) names the banks list and one
// bank. The other routes this area reads are declared here, each cited to the
// backend file that serves it, so the shared table stays one file per lane.
import { useCallback, useRef, useState } from 'react'
import { useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient, type QueryKey } from '@tanstack/react-query'
import { Hal0Error, api } from '../client'
import { promptForRefusedAction } from '../../lib/queryClient'
import { V2 } from './endpoints'
import { areaKey, reasonFor, useAreaQuery, type AreaQuery } from './index'
import type { Agent, Bank, MemoryItem, SlotLike } from './types'
import { pageBody } from '../../areas/memory/knowledge/tree'

const enc = encodeURIComponent

/** The bank every agent with a shared grant reads. src/hal0/memory/bank_layout.py:102 */
export const SHARED_BANK = 'hal0:shared'

/** One private bank per agent (backend plan lane E: src/hal0/memory/layout2.py). */
const AGENT_BANK_PREFIX = 'hal0:agent:'
export const privateBank = (agent: string): string => `${AGENT_BANK_PREFIX}${agent}`

/** Routes this area reads that the shared 2.0 route table does not name. */
export const MEM = {
  /** One bank's memories. src/hal0/api/routes/memory_admin.py:1062 */
  bankMemories: (bank: string) => `/api/memory/banks/${enc(bank)}/memories`,
  /** One memory of one bank; PATCH edits its text. src/hal0/api/routes/memory_admin.py:1082 */
  bankMemory: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/memories/${enc(id)}`,
  /** The settings of one bank; `config.enable_observations` is its consolidation switch. src/hal0/api/routes/memory_admin.py:1014 */
  bankConfig: (bank: string) => `/api/memory/banks/${enc(bank)}/config`,
  /** Find memories in one bank by meaning: POST `{query, max_tokens}`, answer `{results}`. src/hal0/api/routes/memory_admin.py:1087 */
  bankRecall: (bank: string) => `/api/memory/banks/${enc(bank)}/recall`,
  /** The edit history of one observation (a consolidation summary). src/hal0/api/routes/memory_admin.py:1037 */
  bankMemoryHistory: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/memories/${enc(id)}/history`,
  /** The memories of one bank as a graph slice: `{nodes, edges, total_units, truncated}`. src/hal0/api/routes/memory_admin.py:412 */
  bankSubgraph: (bank: string) => `/api/memory/banks/${enc(bank)}/graph/subgraph`,
  /** Counters of one bank. src/hal0/api/routes/memory_admin.py:281 */
  bankStats: (bank: string) => `/api/memory/banks/${enc(bank)}/stats`,
  /** Run consolidation for one bank now. src/hal0/api/routes/memory_admin.py:1195 */
  consolidate: (bank: string) => `/api/memory/banks/${enc(bank)}/consolidate`,
  consolidationRecover: (bank: string) => `/api/memory/banks/${enc(bank)}/consolidation/recover`,
  /** Mental models of one bank. src/hal0/api/routes/memory_admin.py:1095 */
  mentalModels: (bank: string) => `/api/memory/banks/${enc(bank)}/mental-models`,
  /** One mental model. src/hal0/api/routes/memory_admin.py:1104 */
  mentalModel: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/mental-models/${enc(id)}`,
  /** Refresh one mental model. src/hal0/api/routes/memory_admin.py:1114 */
  mentalModelRefresh: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/mental-models/${enc(id)}/refresh`,
  /** The engine's document tree of one bank: folders and pages. src/hal0/api/routes/memory_admin.py:1134 */
  knowledgeTree: (bank: string) => `/api/memory/banks/${enc(bank)}/knowledge-base/tree`,
  /** One knowledge page, with its text. src/hal0/api/routes/memory_admin.py:1149 */
  knowledgePage: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/knowledge-base/pages/${enc(id)}`,
  /** Directives of one bank: GET answers `{items}`. src/hal0/api/routes/memory_admin.py:1153 */
  directives: (bank: string) => `/api/memory/banks/${enc(bank)}/directives`,
  /** One directive: PATCH and DELETE. src/hal0/api/routes/memory_admin.py:1155 */
  directive: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/directives/${enc(id)}`,
  /** What hal0-api last did to keep mental models fresh (ADR-0060). src/hal0/api/routes/memory_admin.py:1374 */
  refreshPolicy: '/api/memory/refresh-policy',
  /** The engine card. src/hal0/api/routes/memory_admin.py:199 */
  engine: '/api/memory/engine',
  /** hal0's settings; `memory.models` and `memory.decision` hold the reranker and decision model. src/hal0/api/routes/settings.py:334 */
  settings: '/api/settings',
  /** Does memory need the operator, and what first. src/hal0/api/routes/memory_health.py:78 */
  health: '/api/memory/health',
  /** The slot the engine runs on, and the slots it may use. src/hal0/api/routes/memory.py:510 */
  graphStatus: '/api/memory/graph/status',
  /** Memory's own models: embeddings, reranker, decision model. src/hal0/api/routes/memory_lanes.py:391 */
  models: '/api/memory/models',
  /** Set the slot the engine runs on. src/hal0/api/routes/memory.py:1045 */
  graph: '/api/memory/graph',
  /** Run every failed write and extraction again. src/hal0/api/routes/memory.py:924 */
  graphRetry: '/api/memory/graph/retry',
  /** The memory engine's lifecycle: start, stop, restart. src/hal0/api/routes/services.py:257 */
  serviceAction: (id: string) => `/api/services/${enc(id)}/action`,
  /** Wipe one bank; the gate wants the bank id echoed back. src/hal0/api/routes/memory_admin.py:739 */
  emptyBank: (bank: string) => `/api/memory/banks/${enc(bank)}/memories?confirm=${enc(bank)}`,
  /** The export of one bank. src/hal0/api/routes/memory_admin.py:1207 */
  exportBank: (bank: string) => `/api/memory/banks/${enc(bank)}/export`,
  /** Delete a whole bank; the gate wants the bank id echoed back. src/hal0/api/routes/memory_admin.py:719 */
  deleteBank: (bank: string) => `/api/memory/banks/${enc(bank)}?confirm=${enc(bank)}`,
  /** How many memories were written each day: `{buckets: [{time, world, experience, observation}]}`. src/hal0/api/routes/memory_admin.py:1008 */
  bankTimeseries: (bank: string, period: string) => `/api/memory/banks/${enc(bank)}/stats/timeseries?period=${enc(period)}`,
  /** The documents a bank's memories were extracted from. src/hal0/api/routes/memory_admin.py:1051 */
  bankDocuments: (bank: string, limit: number) => `/api/memory/banks/${enc(bank)}/documents?limit=${limit}`,
  /** Extract a document again. src/hal0/api/routes/memory_admin.py:1075 */
  documentReprocess: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/documents/${enc(id)}/reprocess`,
  /** Ask a bank a question: POST `{query}`, answer `{text}`. src/hal0/api/routes/memory_admin.py:1088 */
  bankReflect: (bank: string) => `/api/memory/banks/${enc(bank)}/reflect`,
  /** The tags used in one bank, with how many memories carry each: `{items: [{tag, count}]}`. src/hal0/api/routes/memory_admin.py:1078 */
  bankTags: (bank: string) => `/api/memory/banks/${enc(bank)}/tags`,
  /** The memories of one bank ranked: `sort=salience` puts the most connected first. src/hal0/api/routes/memory_admin.py:494 */
  bankUnits: (bank: string) => `/api/memory/banks/${enc(bank)}/units`,
} as const

const HEALTH_KEY = ['memory', 'health'] as const

/** The service id of the memory engine. src/hal0/services/registry.py:162 */
export const ENGINE_SERVICE = 'hindsight'

/** A bank as this area reads it: the shared record plus the last consolidation result. */
export interface BankRow extends Bank {
  /** What the last consolidation run reported, in one line. Null when there was none. */
  last_result: string | null
  /** Writes and consolidation runs the engine has not finished. */
  waiting: number
  /** Writes and consolidation runs that failed. */
  failed: number
  /** Consolidation runs the engine has queued but not finished (`pending_consolidation`). */
  waiting_consolidation?: number
  /** Consolidation runs that failed (`failed_consolidation`). */
  failed_consolidation?: number
  /** Writes that failed (`failed_operations`). */
  failed_operations?: number
  /** When the last consolidation finished (`last_consolidated_at`), or null when none has. */
  last_consolidated_at?: string | null
  /** What the bank is for: the persona reflect answers with (`mission`, set as `reflect_mission`). */
  mission?: string
}

/** How fresh a mental model is: written from the bank's memories, behind them, or its last refresh failed. */
export type ModelState = 'fresh' | 'stale' | 'failed'

/** A mental model: a standing answer to a question, written from the memories of one bank. src/hal0/memory/hindsight_client.py:553 */
export interface MentalModel {
  id: string
  name: string
  bank: string
  /** The question it answers (`source_query`). */
  question: string
  /** The answer agents read (`content`); empty before the first refresh. */
  content: string
  tags: string[]
  /** When it was last written (`last_refreshed_at`). The engine sets it to the creation time, so it says nothing until `content` is not empty. */
  refreshed_at: string | null
  /** The engine reports newer memories than the model was built from (`is_stale`). */
  stale: boolean
  /** The last refresh failed (`last_refresh_failed_at` is set). */
  refresh_failed: boolean
  /** How many memories the last refresh drew on (`reflect_response.based_on`), when the engine sent it. */
  written_from: number | null
}

export const modelState = (m: Pick<MentalModel, 'stale' | 'refresh_failed'>): ModelState => (m.refresh_failed ? 'failed' : m.stale ? 'stale' : 'fresh')

/** Directive priority: the engine stores an integer, hal0 offers three steps. */
export type DirectivePriority = 'high' | 'normal' | 'low'
export const PRIORITY_VALUE: Record<DirectivePriority, number> = { high: 10, normal: 0, low: -10 }
export const priorityOf = (n: number): DirectivePriority => (n > 0 ? 'high' : n < 0 ? 'low' : 'normal')

/** A directive: a rule every agent using the bank follows when it stores or recalls. */
export interface Directive {
  id: string
  /** The rule (`content`). */
  rule: string
  priority: DirectivePriority
  /** `is_active`. */
  active: boolean
  bank: string
}

/** The engine card. */
export interface EngineState {
  enabled: boolean
  reachable: boolean
  version: string | null
}

const str = (v: unknown): string => (typeof v === 'string' ? v : '')
const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === 'object' ? (v as Record<string, unknown>) : {})
const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : [])
/** A count the engine reported, or null when it did not (0 is a real count). */
const count = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null)

/** A bank record as the engine lists it (`bank_id`, `fact_count`; see engine-shapes.json). */
export function toBankRow(raw: unknown): BankRow {
  const o = obj(raw)
  const id = str(o.bank_id) || str(o.id)
  const agent = id.startsWith(AGENT_BANK_PREFIX) ? id.slice(AGENT_BANK_PREFIX.length) : null
  // The 1.x private bank has no agent in its id; it is still not the shared one.
  const kind: Bank['kind'] = id === SHARED_BANK || id === '' ? 'shared' : 'private'
  return {
    id,
    name: str(o.name) || (kind === 'shared' ? 'shared' : agent || id),
    kind,
    agent,
    consolidation: o.consolidation === true,
    memories: 'fact_count' in o ? num(o.fact_count) : num(o.memories),
    last_result: typeof o.last_result === 'string' ? o.last_result : null,
    waiting: 0,
    failed: 0,
    mission: str(o.mission),
  }
}

/** Whether the engine consolidates a bank: `GET /banks/{id}/config` answers `{ config: { enable_observations } }`. */
export function observationsOn(raw: unknown): boolean {
  return obj(obj(raw).config).enable_observations === true
}

/** The counters of one bank that are waiting or failed, and when it last consolidated, from `/banks/{id}/stats`. */
export function toBankCounts(raw: unknown): {
  waiting: number
  failed: number
  waiting_consolidation: number
  failed_consolidation: number
  failed_operations: number
  last_consolidated_at: string | null
} {
  const o = obj(raw)
  return {
    waiting: num(o.pending_operations) + num(o.pending_consolidation),
    failed: num(o.failed_operations) + num(o.failed_consolidation),
    waiting_consolidation: num(o.pending_consolidation),
    failed_consolidation: num(o.failed_consolidation),
    failed_operations: num(o.failed_operations),
    last_consolidated_at: typeof o.last_consolidated_at === 'string' ? o.last_consolidated_at : null,
  }
}

/** A bank list as the area reads it: a bare array, or `{ banks: [...] }`. */
export function toBankRows(raw: unknown): BankRow[] {
  const rows = Array.isArray(raw) ? raw : list(obj(raw).banks)
  return rows.map(toBankRow)
}

/** A memory record as the area reads it. */
/** The value of a `name:value` tag. The engine row has no field for where a memory came from; hal0 writes it as tags. */
const tagValue = (tags: string[], name: string): string | null => {
  const hit = tags.find((t) => t.startsWith(`${name}:`))
  return hit ? hit.slice(name.length + 1) : null
}

const KIND_OF_FACT_TYPE: Record<string, MemoryItem['kind']> = { world: 'fact', experience: 'event', observation: 'learned' }

/** A memory row as the engine sends it. The writer is the `agent:` tag, the time `mentioned_at`, wrong is `state: invalidated`. */
export function toMemoryItem(raw: unknown, fallbackBank = ''): MemoryItem {
  const o = obj(raw)
  const tags = list(o.tags).filter((t): t is string => typeof t === 'string')
  const kindTag = tagValue(tags, 'kind')
  return {
    id: str(o.id),
    text: str(o.text),
    bank: str(o.bank) || fallbackBank,
    tags,
    kind: KIND_OF_FACT_TYPE[str(o.fact_type) || str(o.type)] ?? 'fact',
    agent: tagValue(tags, 'agent') || '',
    source: str(obj(o.metadata).source),
    durable: kindTag === 'durable' ? true : kindTag === 'ephemeral' ? false : null,
    sources: list(o.source_memory_ids ?? o.source_fact_ids).filter((t): t is string => typeof t === 'string'),
    state: o.state === 'invalidated' ? 'invalidated' : 'valid',
    // The list route sends the names as one comma string, recall as a list.
    entities: (Array.isArray(o.entities) ? o.entities.map(str) : str(o.entities).split(','))
      .map((e) => e.trim())
      .filter((e) => e && e !== 'None'),
    created_at: str(o.mentioned_at) || str(o.date),
    document_id: str(o.document_id),
  }
}

/** The shared bank, or the agent that owns a private one. */
export function bankLabel(b: Bank): string {
  if (b.kind === 'shared') return 'shared'
  return b.agent ?? b.name
}

/** How many banks consolidate, and how many there are. */
export function consolidationSummary(banks: Bank[]): { on: number; total: number } {
  return { on: banks.filter((b) => b.consolidation).length, total: banks.length }
}

/** A memory consolidation wrote: a summary built from other memories. */
export function isPromoted(m: MemoryItem): boolean {
  return m.kind === 'learned'
}

/** The project a memory belongs to, from its tags. */
export function projectTag(m: MemoryItem): string | null {
  const tag = m.tags.find((t) => t.startsWith('project:'))
  return tag ? tag.slice('project:'.length) : null
}

/** How a memory was saved: asked for, caught by a hook, or written by consolidation. */
export type MemoryHow = 'asked' | 'hook' | 'consolidated'
export function memoryHow(m: MemoryItem): MemoryHow {
  if (isPromoted(m)) return 'consolidated'
  return m.durable === false ? 'hook' : 'asked'
}

/** Tags that route the engine, not tags a person reads: `visibility:*` and the `kind:` durability marker. */
export function isPlumbingTag(tag: string): boolean {
  return tag.startsWith('visibility:') || tag.startsWith('kind:')
}

/** The tags a person reads on a memory: the writer's `agent:` tag is shown as a monogram, so it stays out too. */
export function readableTags(m: Pick<MemoryItem, 'tags'>): string[] {
  return m.tags.filter((t) => !isPlumbingTag(t) && !t.startsWith('agent:'))
}

/** A slot that can run a model, so consolidation may run on it. */
export function isModelSlot(s: SlotLike): boolean {
  return (s.type === 'llm' || s.type === 'text') && Boolean(s.model)
}

export const BANKS_KEY = ['memory', 'banks'] as const

export interface MemoryMutation<TBody, TOut> {
  run(body: TBody): Promise<TOut>
  pending: boolean
  error: string | null
}

/** One request at a time: a second `run` returns the request already in flight. */
function useMemoryMutation<TBody, TOut>(
  send: (body: TBody) => Promise<TOut>,
  invalidate: QueryKey[],
): MemoryMutation<TBody, TOut> {
  const qc = useQueryClient()
  // As useAreaMutation: a repeat shares the running answer, a different request is always sent.
  const inflight = useRef(new Map<string, Promise<TOut>>())
  const [error, setError] = useState<string | null>(null)
  const m = useMutation<TOut, Error, TBody>({ mutationFn: send })
  const { mutateAsync } = m
  const run = useCallback(
    (body: TBody): Promise<TOut> => {
      const same = JSON.stringify(body) ?? ''
      const running = inflight.current.get(same)
      if (running) return running
      setError(null)
      const p = mutateAsync(body)
        .then(async (out) => {
          await Promise.all(invalidate.map((k) => qc.invalidateQueries({ queryKey: k })))
          return out
        })
        .catch((e: unknown) => {
          promptForRefusedAction(e)
          setError(e instanceof Error ? e.message : String(e))
          throw e
        })
        .finally(() => {
          inflight.current.delete(same)
        })
      inflight.current.set(same, p)
      return p
    },
    [mutateAsync, invalidate, qc],
  )
  return { run, pending: m.isPending, error }
}

/**
 * Who reads and who writes one bank, from the agents' grants (GET /api/identity/agents; Grants in
 * src/hal0/identity/records.py:38). The shared bank is read by agents whose `shared` is read or write
 * and written by those whose `shared` is write; a private bank belongs to one agent, whose
 * `private_read` and `private_write` say whether it may use it. The 1.x private bank has no owner.
 */
export function bankWho(agents: Agent[], bank: Pick<BankRow, 'kind' | 'agent'>): { read: string[]; write: string[] } {
  if (bank.kind === 'shared') {
    return {
      read: agents.filter((a) => a.grants.shared === 'read' || a.grants.shared === 'write').map((a) => a.name),
      write: agents.filter((a) => a.grants.shared === 'write').map((a) => a.name),
    }
  }
  const owner = agents.find((a) => a.name === bank.agent)
  return {
    read: owner && owner.grants.private_read ? [owner.name] : [],
    write: owner && owner.grants.private_write ? [owner.name] : [],
  }
}

/** Every bank, with its consolidation state. */
export function useBanks(): AreaQuery<BankRow[]> {
  const q = useAreaQuery<unknown>(BANKS_KEY, V2.banks)
  const rows = q.status === 'ok' ? toBankRows(q.data) : []
  // The counters and the consolidation switch are not in the list: one read each per bank. A bank whose
  // reads fail shows none and off; it does not blank the list.
  const stats = useQueries({
    queries: rows.map((b) => ({ queryKey: [...BANKS_KEY, 'stats', b.id], queryFn: () => api<unknown>(MEM.bankStats(b.id)), retry: false })),
  })
  const configs = useQueries({
    queries: rows.map((b) => ({ queryKey: [...BANKS_KEY, 'config', b.id], queryFn: () => api<unknown>(MEM.bankConfig(b.id)), retry: false })),
  })
  if (q.status !== 'ok') return q
  return {
    status: 'ok',
    data: rows.map((b, i) => ({ ...b, ...toBankCounts(stats[i]?.data), consolidation: observationsOn(configs[i]?.data) })),
  }
}

/** Consolidation is the engine's `enable_observations` bank setting; the config update is partial. */
async function setObservations(bank: string, on: boolean): Promise<void> {
  await api(MEM.bankConfig(bank), { method: 'PATCH', body: { updates: { enable_observations: on } } })
}

export interface BankToggle {
  id: string
  consolidation: boolean
}

/** Turn consolidation on or off for one bank. */
export function useSetBankConsolidation(): MemoryMutation<BankToggle, void> {
  return useMemoryMutation<BankToggle, void>(
    async (b) => {
      await setObservations(b.id, b.consolidation)
    },
    [BANKS_KEY],
  )
}

export interface AllBanksToggle {
  ids: string[]
  consolidation: boolean
}

/** Turn consolidation on or off for every bank, one request each. */
export function useSetAllConsolidation(): MemoryMutation<AllBanksToggle, void> {
  return useMemoryMutation<AllBanksToggle, void>(
    async (b) => {
      for (const id of b.ids) {
        await setObservations(id, b.consolidation)
      }
    },
    [BANKS_KEY],
  )
}

export interface ConsolidationRun {
  id: string
}

export interface ConsolidationResult {
  promoted: number
  written: number
}

/** Run consolidation for one bank now, without turning it on. */
export function useRunConsolidation(): MemoryMutation<ConsolidationRun, ConsolidationResult> {
  return useMemoryMutation<ConsolidationRun, ConsolidationResult>(
    async (b) => {
      const raw = obj(await api<unknown>(MEM.consolidate(b.id), { method: 'POST', body: {} }))
      return { promoted: num(raw.promoted), written: num(raw.written) }
    },
    [BANKS_KEY],
  )
}

/**
 * Retry the memories of one bank that failed consolidation: the engine resets them, then a run
 * consolidates them again (#4586). src/hal0/api/routes/memory_admin.py:1193
 */
export function useRetryFailedConsolidation(): MemoryMutation<ConsolidationRun, ConsolidationResult> {
  return useMemoryMutation<ConsolidationRun, ConsolidationResult>(
    async (b) => {
      await api(MEM.consolidationRecover(b.id), { method: 'POST', body: {} })
      const raw = obj(await api<unknown>(MEM.consolidate(b.id), { method: 'POST', body: {} }))
      return { promoted: num(raw.promoted), written: num(raw.written) }
    },
    [BANKS_KEY],
  )
}

/** The memories of one bank. */
export function useMemoryItems(bank: string): AreaQuery<MemoryItem[]> {
  const q = useAreaQuery<unknown>(['memory', 'memories', bank], MEM.bankMemories(bank))
  if (q.status !== 'ok') return q
  const rows = Array.isArray(q.data) ? q.data : list(obj(q.data).items)
  return { status: 'ok', data: rows.map((r) => toMemoryItem(r, bank)) }
}

/** How many memories one request asks for; the engine's own default is 100. */
export const MEMORY_PAGE = 100

export interface MemoryPages {
  items: AreaQuery<MemoryItem[]>
  /** The bank's true count from the engine, or null when it did not say. */
  total: number | null
  hasMore: boolean
  loadingMore: boolean
  loadMore: () => void
}

/** What the engine narrows and orders itself, so a filter reaches the whole bank and not the loaded page (#4652). */
export interface MemoryServerFilters {
  /** Kinds as a comma list such as `fact,event`; empty is every kind. */
  kind?: string
  tag?: string
  /** The first and last day, `YYYY-MM-DD`; empty is open. */
  from?: string
  to?: string
  /** The document the memories came from. */
  src?: string
  /** `connected` puts the most linked memories first; anything else is newest first. */
  sort?: string
}

const FACT_TYPE_OF_KIND: Record<string, string> = { fact: 'world', event: 'experience', learned: 'observation' }

/** The query string of the ranked route for a filter, or null when the plain list answers it. src/hal0/api/routes/memory_admin.py:494 */
export function unitsQuery(f: MemoryServerFilters): URLSearchParams | null {
  const p = new URLSearchParams()
  const types = (f.kind ?? '').split(',').map((k) => FACT_TYPE_OF_KIND[k]).filter(Boolean)
  if (types.length > 0) p.set('type', types.join(','))
  if (f.tag) p.set('tags', f.tag)
  if (f.from) p.set('from', f.from)
  if (f.to) p.set('to', f.to)
  if (f.src) p.set('document_id', f.src)
  if (f.sort === 'connected') p.set('sort', 'salience')
  return [...p.keys()].length === 0 ? null : p
}

/**
 * The memories of one bank, a page at a time (limit/offset on the engine's list route, which
 * answers `{ items, total, limit, offset }`). Load more appends the next page (#4575). A filter
 * or a sort goes to the ranked route instead, which narrows the whole bank and answers
 * `{ items, total_matched, next_offset }`, so a match beyond the first page is found (#4652).
 */
export function useMemoryPages(bank: string, filters: MemoryServerFilters = {}): MemoryPages {
  const ranked = unitsQuery(filters)
  const rankedKey = ranked ? ranked.toString() : ''
  const q = useInfiniteQuery({
    queryKey: areaKey(['memory', 'memories', bank, 'pages', rankedKey]),
    initialPageParam: 0,
    queryFn: async ({ pageParam }) => {
      if (ranked === null) return api<unknown>(`${MEM.bankMemories(bank)}?limit=${MEMORY_PAGE}&offset=${pageParam}`)
      const p = new URLSearchParams(ranked)
      p.set('limit', String(MEMORY_PAGE))
      p.set('offset', String(pageParam))
      return api<unknown>(`${MEM.bankUnits(bank)}?${p.toString()}`)
    },
    getNextPageParam: (last, all) => {
      const rows = Array.isArray(last) ? last : list(obj(last).items)
      const loaded = all.reduce<number>((n, p) => n + (Array.isArray(p) ? p.length : list(obj(p).items).length), 0)
      if (ranked !== null) {
        const next = obj(last).next_offset
        return typeof next === 'number' ? next : undefined
      }
      const total = Array.isArray(last) ? null : count(obj(last).total)
      if (rows.length === 0) return undefined
      if (total !== null) return loaded < total ? loaded : undefined
      return rows.length >= MEMORY_PAGE ? loaded : undefined
    },
    retry: false,
  })
  const pages = q.data?.pages ?? []
  const last = pages[pages.length - 1]
  const total = last === undefined || Array.isArray(last) ? null : count(obj(last).total ?? obj(last).total_matched)
  const items: AreaQuery<MemoryItem[]> = q.isError
    ? { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
    : q.data === undefined
      ? { status: 'loading' }
      : { status: 'ok', data: pages.flatMap((p) => (Array.isArray(p) ? p : list(obj(p).items)).map((r) => toMemoryItem(r, bank))) }
  return { items, total, hasMore: q.hasNextPage === true, loadingMore: q.isFetchingNextPage, loadMore: () => void q.fetchNextPage() }
}

/** One memory, or nothing when no memory is selected. */
export function useMemoryItem(id: string | null): AreaQuery<MemoryItem> {
  const q = useQuery<MemoryItem, Error>({
    queryKey: ['memory', 'item', id],
    queryFn: async () => {
      return toMemoryItem(await api<unknown>(V2.memory(id as string)))
    },
    enabled: id !== null,
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

export interface MemoryEdit {
  bank: string
  id: string
  text?: string
  /** A memory marked wrong stays in the history; agents stop recalling it. */
  wrong?: boolean
}

export interface PromoteResult {
  /** The shared copy's id. */
  id: string
  alreadyPromoted: boolean
}

/** The tags a promotable memory carries one of. src/hal0/memory/layout2.py WRITE_KINDS */
const WRITE_KINDS = ['fact', 'decision', 'outcome', 'plan']

/** May this memory be copied to shared memory? The same rule promote_memory refuses by. */
export function canPromote(m: MemoryItem): boolean {
  return m.bank.startsWith('hal0:agent:') && m.state !== 'invalidated' && !m.tags.includes('session') && m.tags.some((t) => WRITE_KINDS.includes(t))
}

/** Copy a memory from a private bank to the shared bank; the original stays. src/hal0/api/routes/memory2.py promote_memory */
export function usePromoteMemory(): MemoryMutation<{ bank: string; id: string }, PromoteResult> {
  return useMemoryMutation<{ bank: string; id: string }, PromoteResult>(
    async (m) => {
      const raw = obj(await api<unknown>(V2.memoryPromote(m.id), { method: 'POST', body: { bank: m.bank } }))
      return { id: String(raw.id ?? ''), alreadyPromoted: raw.already_promoted === true }
    },
    [['memory', 'memories']],
  )
}

/** Edit a memory, mark it wrong, or restore it. The engine takes `state` as `invalidated` or `valid`. src/hal0/api/routes/memory_admin.py:1260 */
export function useEditMemory(): MemoryMutation<MemoryEdit, void> {
  return useMemoryMutation<MemoryEdit, void>(
    async (e) => {
      const body: Record<string, unknown> = {}
      if (e.text !== undefined) body.text = e.text
      if (e.wrong !== undefined) body.state = e.wrong ? 'invalidated' : 'valid'
      await api(MEM.bankMemory(e.bank, e.id), { method: 'PATCH', body })
    },
    [['memory', 'memories']],
  )
}

/** Pages of the engine's knowledge base are not shown: a page is a mental model the engine generated, and the prototype lists none. `exclude_pages` keeps them out of the list. */
const MODELS_QUERY = '?detail=content&exclude_pages=true'

const countBasedOn = (raw: unknown): number | null => {
  const b = obj(obj(raw).based_on)
  const lists = Object.values(b).filter(Array.isArray)
  return lists.length ? lists.reduce((n, l) => n + (l as unknown[]).length, 0) : null
}

/** One mental model as the engine sends it (MentalModelResponse): `source_query`, `content`, `is_stale`, `last_refreshed_at`, `last_refresh_failed_at`, `reflect_response.based_on`. */
export function toMentalModel(raw: unknown, bank: string): MentalModel {
  const o = obj(raw)
  return {
    id: str(o.id),
    name: str(o.name),
    bank: str(o.bank_id) || bank,
    question: str(o.source_query),
    content: str(o.content),
    tags: list(o.tags).filter((t): t is string => typeof t === 'string'),
    refreshed_at: str(o.last_refreshed_at) || null,
    stale: o.is_stale === true,
    refresh_failed: Boolean(o.last_refresh_failed_at),
    written_from: countBasedOn(o.reflect_response),
  }
}

const modelRows = (raw: unknown): unknown[] => (Array.isArray(raw) ? raw : list(obj(raw).items))

/** The mental models of one bank. */
export function useMentalModels(bank: string, opts: { refetchMs?: number } = {}): AreaQuery<MentalModel[]> {
  const q = useAreaQuery<unknown>(['memory', 'models', bank], `${MEM.mentalModels(bank)}${MODELS_QUERY}`, { refetchMs: opts.refetchMs })
  if (q.status !== 'ok') return q
  return { status: 'ok', data: modelRows(q.data).map((r) => toMentalModel(r, bank)) }
}

/** One mental model with everything the engine keeps for it (the drawer reads this). */
export function useMentalModel(bank: string, id: string): AreaQuery<MentalModel> {
  const q = useAreaQuery<unknown>(['memory', 'model', bank, id], MEM.mentalModel(bank, id))
  if (q.status !== 'ok') return q
  return { status: 'ok', data: toMentalModel(q.data, bank) }
}

/** The mental models of every bank given, for the overview's stale-model issue. A bank whose list cannot be read adds none. */
export function useAllMentalModels(banks: BankRow[]): MentalModel[] {
  const results = useQueries({
    queries: banks.map((b) => ({
      queryKey: ['memory', 'models', b.id, 'overview'],
      queryFn: () => api<unknown>(`${MEM.mentalModels(b.id)}${MODELS_QUERY}`),
      retry: false,
    })),
  })
  return results.flatMap((r, i) => (r.data === undefined ? [] : modelRows(r.data).map((m) => toMentalModel(m, banks[i].id))))
}

const MODEL_KEYS: QueryKey[] = [['memory', 'models'], ['memory', 'model'], ['memory', 'tree'], ['memory', 'page']]

export interface ModelDraft {
  bank: string
  /** Set to edit that model; left out to create one. */
  id?: string
  name: string
  question: string
  /** The question is not the one the model was written from, so the answer is written again. */
  questionChanged?: boolean
}

/** Create a mental model, or change its name and question. The engine writes the answer when it is created; a changed question asks for a refresh. */
export function useSaveMentalModel(): MemoryMutation<ModelDraft, void> {
  return useMemoryMutation<ModelDraft, void>(async (d) => {
    if (d.id) {
      await api(MEM.mentalModel(d.bank, d.id), { method: 'PATCH', body: { name: d.name, source_query: d.question } })
      if (d.questionChanged) await api(MEM.mentalModelRefresh(d.bank, d.id), { method: 'POST', body: {} })
    } else await api(MEM.mentalModels(d.bank), { method: 'POST', body: { name: d.name, source_query: d.question } })
  }, MODEL_KEYS)
}

/** Delete one mental model. */
export function useDeleteMentalModel(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(async (t) => {
    await api(MEM.mentalModel(t.bank, t.id), { method: 'DELETE' })
  }, MODEL_KEYS)
}

/** Refresh one mental model now. The engine queues the rewrite. */
export function useRefreshMentalModel(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(async (t) => {
    await api(MEM.mentalModelRefresh(t.bank, t.id), { method: 'POST', body: {} })
  }, MODEL_KEYS)
}

/** One directive as the engine sends it (DirectiveResponse): `content`, `priority` (an integer), `is_active`. */
export function toDirective(raw: unknown, bank: string): Directive {
  const o = obj(raw)
  return {
    id: str(o.id),
    rule: str(o.content),
    priority: priorityOf(typeof o.priority === 'number' ? o.priority : 0),
    active: o.is_active !== false,
    bank: str(o.bank_id) || bank,
  }
}

/** The directives of one bank, the highest priority first. */
export function useDirectives(bank: string): AreaQuery<Directive[]> {
  const q = useAreaQuery<unknown>(['memory', 'directives', bank], MEM.directives(bank))
  if (q.status !== 'ok') return q
  const rows = (Array.isArray(q.data) ? q.data : list(obj(q.data).items)).map((r) => ({ d: toDirective(r, bank), n: typeof obj(r).priority === 'number' ? (obj(r).priority as number) : 0 }))
  return { status: 'ok', data: rows.sort((a, b) => b.n - a.n).map((r) => r.d) }
}

export interface DirectiveDraft {
  bank: string
  id?: string
  rule: string
  /** Left out to keep the priority the engine has. */
  priority?: DirectivePriority
}

/** The engine wants a name; the rule's first words make one. */
const directiveName = (rule: string): string => (rule.length > 60 ? `${rule.slice(0, 57).trimEnd()}...` : rule)

const DIRECTIVE_KEYS: QueryKey[] = [['memory', 'directives']]

/** Create a directive, or change its rule and priority. */
export function useSaveDirective(): MemoryMutation<DirectiveDraft, void> {
  return useMemoryMutation<DirectiveDraft, void>(async (d) => {
    const body = { name: directiveName(d.rule), content: d.rule, ...(d.priority ? { priority: PRIORITY_VALUE[d.priority] } : {}) }
    if (d.id) await api(MEM.directive(d.bank, d.id), { method: 'PATCH', body })
    else await api(MEM.directives(d.bank), { method: 'POST', body: { ...body, priority: body.priority ?? 0, is_active: true } })
  }, DIRECTIVE_KEYS)
}

/** Turn one directive on or off. */
export function useToggleDirective(): MemoryMutation<{ bank: string; id: string; active: boolean }, void> {
  return useMemoryMutation<{ bank: string; id: string; active: boolean }, void>(async (t) => {
    await api(MEM.directive(t.bank, t.id), { method: 'PATCH', body: { is_active: t.active } })
  }, DIRECTIVE_KEYS)
}

/** Delete one directive. */
export function useDeleteDirective(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(async (t) => {
    await api(MEM.directive(t.bank, t.id), { method: 'DELETE' })
  }, DIRECTIVE_KEYS)
}

/** One node of the engine's document tree. A folder holds nodes; a page holds text. */
export interface KnowledgeNode {
  id: string
  kind: 'folder' | 'page'
  name: string
  children: KnowledgeNode[]
  /** The mental model a page is written from (its stale and failed marks live there). */
  modelId: string | null
  stale: boolean
  failed: boolean
}

function toKnowledgeNode(raw: unknown): KnowledgeNode | null {
  const o = obj(raw)
  const id = str(o.id) || str(o.page_id)
  if (!id) return null
  const kind = str(o.kind) || str(o.type)
  return {
    id,
    kind: kind === 'folder' ? 'folder' : 'page',
    name: str(o.name) || id,
    children: list(o.children).map(toKnowledgeNode).filter((n): n is KnowledgeNode => n !== null),
    modelId: str(o.mental_model_id) || null,
    stale: o.is_stale === true,
    failed: Boolean(o.last_refresh_failed_at),
  }
}

/** The tree of one bank. The engine answers `{roots}`; `nodes`, `children` and `items` are read too, as the CLI reads them. */
export function toKnowledgeTree(raw: unknown): KnowledgeNode[] {
  const o = obj(raw)
  const rows = Array.isArray(raw) ? raw : [o.roots, o.nodes, o.children, o.items].find(Array.isArray) ?? []
  return (rows as unknown[]).map(toKnowledgeNode).filter((n): n is KnowledgeNode => n !== null)
}

/** The engine's knowledge pages of one bank, filed in folders. */
export function useKnowledgeTree(bank: string): AreaQuery<KnowledgeNode[]> {
  const q = useAreaQuery<unknown>(['memory', 'tree', bank], MEM.knowledgeTree(bank))
  if (q.status !== 'ok') return q
  return { status: 'ok', data: toKnowledgeTree(q.data) }
}

/** The text of one page as the engine sends it: `body`, or `content`, or `markdown` under front matter. */
export interface KnowledgePage {
  id: string
  name: string
  body: string | null
}

export function toKnowledgePage(raw: unknown): KnowledgePage {
  const o = obj(raw)
  return { id: str(o.id) || str(o.page_id), name: str(o.name), body: pageBody(o) }
}

/** One page's text; nothing is read until a page is open. */
export function useKnowledgePage(bank: string, id: string | null): AreaQuery<KnowledgePage> {
  const q = useAreaQuery<unknown>(['memory', 'page', bank, id], MEM.knowledgePage(bank, id ?? ''), { enabled: id !== null })
  if (q.status !== 'ok') return q
  return { status: 'ok', data: toKnowledgePage(q.data) }
}

/** When mental models refresh by themselves (`[memory.refresh] pages`, last applied by hal0-api). null when hal0-api has not applied it yet. */
export type RefreshWhen = 'scheduled' | 'after_consolidation' | 'manual'

/** GET /api/memory/refresh-policy: `last_report.policy.pages`. src/hal0/api/routes/memory_admin.py:1374 */
export function useRefreshWhen(): AreaQuery<RefreshWhen | null> {
  const q = useAreaQuery<unknown>(['memory', 'refresh-policy'], MEM.refreshPolicy)
  if (q.status !== 'ok') return q
  const pages = obj(obj(obj(q.data).last_report).policy).pages
  return { status: 'ok', data: pages === 'scheduled' || pages === 'after_consolidation' || pages === 'manual' ? pages : null }
}

// ── Health: the repair path (ADR-0058, decision 12) ────────────────────────────

/** The sections a read can leave unfinished, as `partial` names them. */
export type MemoryHealthSection = 'extraction' | 'embedder' | 'queue' | 'knowledge' | 'banks'

/** One group of failure messages, already reduced to text that is safe to show. */
export interface MemoryHealthErrorGroup {
  message: string
  count: number
}

export interface MemoryHealthExtraction {
  slot: string | null
  /** `dedicated`, `shared` or `custom`. */
  mode: string | null
  /** Whether the slot has a model. `null` when no slot is in play. */
  slot_resolves: boolean | null
  /** Whether the engine's LLM endpoint accepts a connection. `null` when it names none. */
  llm_reachable: boolean | null
  concurrency: number | null
  /** Retain operations that failed in the last 6 hours. */
  failures_6h: number
  /** Up to 5 groups, most frequent first. */
  top_errors: MemoryHealthErrorGroup[]
}

/** The write gate, while a rebuild of the store holds it. src/hal0/api/routes/memory_health.py */
export interface MemoryHealthWrites {
  paused: true
  /** `embedder_switch`, `fold_in` or `unreadable`. */
  reason: string
  since: string | null
}

export interface MemoryHealthEmbedderId {
  provider: string | null
  model: string | null
}

export interface MemoryHealthEmbedder {
  recorded: MemoryHealthEmbedderId
  configured: MemoryHealthEmbedderId
  mixed: boolean
  needs_switch: boolean
  conflict: unknown
  /** The two differ only because settings still hold the shipped default. */
  informational: boolean
}

/** One bank's share of the queue. A figure that could not be read is `null`. */
export interface MemoryHealthQueueBank {
  bank_id: string
  waiting: number | null
  failed: number | null
  oldest_waiting_s: number | null
  oldest_waiting_any_s?: number | null
}

export interface MemoryHealthQueue {
  /** Operations in the engine's `pending` state, across banks. Split parent batches are left out. */
  waiting: number
  failed: number
  /** Age of the oldest waiting retain that is due (ingest lag). `null` when none is. */
  oldest_waiting_s: number | null
  /** Age of the oldest due operation of any type, refreshes and consolidation included. */
  oldest_waiting_any_s?: number | null
  /** Source memories still to be consolidated, and those whose consolidation failed. */
  consolidation_pending: number
  consolidation_failed: number
  by_bank: MemoryHealthQueueBank[]
  /** A bank held more operations than were read: counts stay exact, ages and reasons are a floor. */
  truncated: boolean
}

export interface MemoryHealthKnowledge {
  pages: number
  pages_stale: number
  models: number
  models_stale: number
  refresh_failed: number
  last_success_at: string | null
}

export interface MemoryHealthBanks {
  layout: string
  total: number | null
  facts: number | null
  /** Banks the two-bank layout retired; listed with `retired: true`, never counted in the queue. */
  retired?: number
  list: Array<{
    bank_id: string
    facts: number | null
    documents: number | null
    retired?: boolean
    /** Two-bank layout: which live bank this is, by hal0's own configured names. */
    role?: 'shared' | 'private' | null
  }>
}

/**
 * One step of the repair path. The first open step is `current`; a later open
 * step is `waiting` and names the open step before it in `waits_on`.
 */
export interface MemoryHealthStep {
  id: 'engine' | 'extraction' | 'queue' | 'fold_in' | 'embedder' | 'knowledge' | string
  state: 'current' | 'waiting' | 'clear'
  waits_on: string | null
  reason_code: string | null
  figures: Record<string, unknown>
}

/** The answer when there is an engine to report on. */
export interface MemoryHealthReport {
  enabled: true
  verdict: 'clear' | 'attention' | 'unreachable'
  checked_at: string
  /** Sections whose reads did not all finish; their figures are what was read. */
  partial: MemoryHealthSection[]
  engine: { reachable: boolean; version: string | null }
  /** Every section below is `null` while the engine is unreachable. */
  extraction: MemoryHealthExtraction | null
  embedder: MemoryHealthEmbedder | null
  queue: MemoryHealthQueue | null
  knowledge: MemoryHealthKnowledge | null
  banks: MemoryHealthBanks | null
  /** Null while writes are allowed; a rebuild of the store holds the gate. */
  writes: MemoryHealthWrites | null
  steps: MemoryHealthStep[]
}

/** The answer with memory off, or on an engine that has no banks or operations. */
export interface MemoryHealthNoPath {
  enabled: boolean
  reason: 'memory_disabled' | 'engine_unsupported'
  checked_at: string
  verdict: null
  partial: []
  steps: []
}

export type MemoryHealth = MemoryHealthReport | MemoryHealthNoPath

/** What the page reads from the health route: the whole answer, or why there is none. */
export type HealthRead =
  | { kind: 'ready'; report: MemoryHealthReport }
  | { kind: 'unreachable'; report: MemoryHealthReport }
  | { kind: 'off' }
  | { kind: 'unsupported' }

/** Sort the route's answer into the states the page has words for. */
export function toHealthRead(raw: unknown): HealthRead {
  const o = obj(raw)
  if (o.enabled === false) return { kind: 'off' }
  if (o.verdict === null && o.reason === 'engine_unsupported') return { kind: 'unsupported' }
  if (!Array.isArray(o.steps) || !o.engine || typeof o.engine !== 'object') throw new Error('The health answer has no engine section.')
  const report = o as unknown as MemoryHealthReport
  return o.verdict === 'unreachable' || obj(o.engine).reachable !== true ? { kind: 'unreachable', report } : { kind: 'ready', report }
}

/** The health read, with the two things a page needs besides the answer. */
export type HealthQuery = AreaQuery<HealthRead> & { checking: boolean; recheck(): void }

/** The composed health answer. The route caches for ten seconds, so a poll every thirty is cheap. src/hal0/api/routes/memory_health.py:78 */
export function useMemoryHealth(): HealthQuery {
  const q = useQuery<HealthRead, Error>({
    queryKey: areaKey(HEALTH_KEY),
    queryFn: async () => toHealthRead(await api<unknown>(MEM.health)),
    refetchInterval: 30_000,
    staleTime: 10_000,
    retry: false,
  })
  const checking = q.isFetching
  const recheck = () => void q.refetch()
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: recheck, checking, recheck }
  if (q.data === undefined) return { status: 'loading', checking, recheck }
  return { status: 'ok', data: q.data, checking, recheck }
}

/** The memory engine card. */
export function useMemoryEngine(): AreaQuery<EngineState> {
  const q = useAreaQuery<unknown>(['memory', 'engine'], MEM.engine)
  if (q.status !== 'ok') return q
  const o = obj(q.data)
  return {
    status: 'ok',
    data: {
      enabled: o.enabled !== false,
      reachable: o.reachable !== false,
      version: typeof o.version === 'string' ? o.version : null,
    },
  }
}

export interface EngineAction {
  action: 'start' | 'stop' | 'restart'
}

/** The slot the memory engine runs on, and the slots it may use. */
export interface EngineSlot {
  extraction_slot: string
  available_slots: string[]
  /** The slot that really serves the consolidation model, or null when none does (`served_by`). */
  served_by: string | null
  /** The whole status answer, for the notes that read throughput and the chunk check from it. */
  status: unknown
}

export function useEngineSlot(): AreaQuery<EngineSlot> {
  const q = useAreaQuery<unknown>(['memory', 'slot'], MEM.graphStatus)
  if (q.status !== 'ok') return q
  const o = obj(q.data)
  return {
    status: 'ok',
    data: {
      extraction_slot: str(o.extraction_slot),
      available_slots: list(o.available_slots).filter((s): s is string => typeof s === 'string'),
      served_by: typeof o.served_by === 'string' && o.served_by ? o.served_by : null,
      status: q.data,
    },
  }
}

/** One of memory's own models as `GET /api/memory/models` names it. */
export interface OwnModel {
  provider: string
  model: string
}

/** The embedding model: what the config asks for, and what the store was built with. */
export interface EmbeddingModel extends OwnModel {
  /** The store holds vectors from another model than the configured one, or from a mix: every memory needs embedding again. */
  needsSwitch: boolean
  /** The store may hold vectors from two embedders. */
  mixed: boolean
  recorded: string
  recordedProvider: string
}

/** The opt-in decision model. */
export interface DecisionModel extends OwnModel {
  enabled: boolean
  reachable: boolean
  installed: boolean
  /** The decision unit runs; null when systemd could not be asked. */
  unitActive: boolean | null
}

export interface MemoryModels {
  embedding: EmbeddingModel
  reranker: OwnModel
  decision: DecisionModel
}

export function toMemoryModels(raw: unknown): MemoryModels {
  const o = obj(raw)
  const e = obj(o.embeddings)
  const r = obj(o.reranker)
  const d = obj(o.decision)
  return {
    embedding: {
      provider: str(e.provider),
      model: str(e.model),
      needsSwitch: e.needs_switch === true,
      mixed: e.mixed === true,
      recorded: str(e.recorded),
      recordedProvider: str(e.recorded_provider),
    },
    reranker: { provider: str(r.provider), model: str(r.model) },
    decision: {
      provider: str(d.provider),
      model: str(d.model),
      enabled: d.enabled === true,
      reachable: d.reachable === true,
      installed: d.installed === true,
      unitActive: typeof d.unit_active === 'boolean' ? d.unit_active : null,
    },
  }
}

export function useMemoryModels(): AreaQuery<MemoryModels> {
  const q = useAreaQuery<unknown>(['memory', 'own-models'], MEM.models)
  if (q.status !== 'ok') return q
  return { status: 'ok', data: toMemoryModels(q.data) }
}

/** The saved settings the model forms start from: the whole `GET /api/settings` body. */
export function useMemorySettings(): AreaQuery<Record<string, unknown>> {
  const q = useAreaQuery<unknown>(['memory', 'settings'], MEM.settings)
  if (q.status !== 'ok') return q
  return { status: 'ok', data: obj(q.data) }
}

/** What a settings save answers. `_hal0.showcase_dropin.error` is set when the engine did not pick the change up. */
export interface SettingsSaved {
  dropinError: string | null
}

/**
 * Save a partial of `[memory.models]` or `[memory.decision]`. hal0-api re-renders the engine's drop-in and
 * restarts the engine before it answers, so the save is the apply. src/hal0/api/routes/settings.py:406
 */
export function useSaveMemoryModels(): MemoryMutation<{ patch: Record<string, unknown> }, SettingsSaved> {
  return useMemoryMutation<{ patch: Record<string, unknown> }, SettingsSaved>(
    async ({ patch }) => {
      const out = await api<unknown>(MEM.settings, { method: 'PUT', body: patch })
      const dropin = obj(obj(obj(out)._hal0).showcase_dropin)
      return { dropinError: typeof dropin.error === 'string' && dropin.error ? dropin.error : null }
    },
    [['memory', 'own-models'], ['memory', 'settings'], HEALTH_KEY],
  )
}

/** Set the slot the memory engine runs on. */
export function useSetEngineSlot(): MemoryMutation<{ slot: string }, void> {
  return useMemoryMutation<{ slot: string }, void>(
    async (s) => {
      await api(MEM.graph, { method: 'PUT', body: { extraction_slot: s.slot } })
    },
    [['memory', 'slot']],
  )
}

/** Start, stop or restart the memory engine. */
export function useEngineAction(): MemoryMutation<EngineAction, void> {
  return useMemoryMutation<EngineAction, void>(
    async (a) => {
      await api(MEM.serviceAction(ENGINE_SERVICE), { method: 'POST', body: { action: a.action } })
    },
    [['memory', 'engine']],
  )
}

/** Wipe every memory of one bank. */
/** What `POST /api/memory/graph/retry` reports: failed operations sent to the engine again, and ones it declined. */
export interface RetryTally {
  queued: number
  skipped: number
}

/** Run every failed write and extraction again, across all banks. src/hal0/api/routes/memory.py:924 */
export function useRetryFailedOperations(): MemoryMutation<void, RetryTally> {
  return useMemoryMutation<void, RetryTally>(
    async () => {
      const o = obj(await api<unknown>(MEM.graphRetry, { method: 'POST', body: {} }))
      return { queued: num(o.queued), skipped: num(o.skipped) }
    },
    [BANKS_KEY],
  )
}

export function useEmptyBank(): MemoryMutation<{ bank: string }, void> {
  return useMemoryMutation<{ bank: string }, void>(
    async (b) => {
      await api(MEM.emptyBank(b.bank), { method: 'DELETE' })
    },
    [['memory', 'memories'], BANKS_KEY],
  )
}

/**
 * The namespace the 1.9 write routes take for a bank: `shared` or `private:<agent>`. The server keeps
 * its own table of namespaces (src/hal0/memory/namespace.py:58); a bank id such as `hal0:shared` is not one.
 */
export function datasetOf(bank: string): string {
  if (bank === SHARED_BANK) return 'shared'
  return bank.startsWith(AGENT_BANK_PREFIX) ? `private:${bank.slice(AGENT_BANK_PREFIX.length)}` : bank
}

/** Save one memory the operator wrote. POST /api/memory/add, as 1.9 did. src/hal0/api/routes/memory.py:1444 */
export function useAddMemory(): MemoryMutation<{ bank: string; text: string }, void> {
  return useMemoryMutation<{ bank: string; text: string }, void>(
    async (m) => {
      await api(V2.memoryAdd, { method: 'POST', body: { text: m.text, dataset: datasetOf(m.bank) } })
    },
    [['memory', 'memories']],
  )
}

/**
 * Delete one memory. POST /api/memory/delete, as 1.9 did: audited (`memory.items.delete`) and gated.
 * The engine deletes whole documents: a fact's id resolves to its document, and every fact of it goes. src/hal0/api/routes/memory.py:2033
 */
export function useDeleteMemory(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(
    async (m) => {
      // An agent's bank goes by its bank id here: the route refuses `private:<agent>` from the operator.
      const dataset = m.bank === SHARED_BANK ? 'shared' : m.bank
      await api(V2.memoryDelete, { method: 'POST', body: { ids: [m.id], dataset } })
    },
    [['memory', 'memories'], ['memory', 'search']],
  )
}

/** The export of one bank, as text. */
export function useExportBank(): MemoryMutation<{ bank: string }, string> {
  return useMemoryMutation<{ bank: string }, string>(
    async (b) => {
      const raw = await api<unknown>(MEM.exportBank(b.bank))
      return typeof raw === 'string' ? raw : JSON.stringify(raw)
    },
    [],
  )
}


/** Memories of one bank found by meaning, best first. Nothing is sent for an empty query. */
export function useMemorySearch(bank: string, query: string): AreaQuery<MemoryItem[]> {
  const q = query.trim()
  const res = useQuery<MemoryItem[], Error>({
    queryKey: ['memory', 'search', bank, q],
    enabled: q.length > 0,
    retry: false,
    queryFn: async () => {
      try {
        const raw = obj(await api<unknown>(MEM.bankRecall(bank), { method: 'POST', body: { query: q, max_tokens: 2048 } }))
        return list(raw.results).map((r) => toMemoryItem(r, bank))
      } catch (e) {
        promptForRefusedAction(e)
        throw e
      }
    },
  })
  if (res.isError) return { status: 'unavailable', reason: reasonFor(res.error), retry: () => void res.refetch() }
  if (res.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: res.data }
}

/** Delete a whole bank, with everything it holds. The route wants the bank id echoed back. */
export function useDeleteBank(): MemoryMutation<{ bank: string }, void> {
  return useMemoryMutation<{ bank: string }, void>(
    async (b) => {
      await api(MEM.deleteBank(b.bank), { method: 'DELETE' })
    },
    [['memory'], BANKS_KEY],
  )
}

/** Set what a bank is for (its reflect mission). An empty text clears it. */
export function useSaveBankMission(): MemoryMutation<{ bank: string; mission: string }, void> {
  return useMemoryMutation<{ bank: string; mission: string }, void>(
    async (b) => {
      await api(MEM.bankConfig(b.bank), { method: 'PATCH', body: { updates: { reflect_mission: b.mission } } })
    },
    [BANKS_KEY],
  )
}

/** What the engine counts in one bank: memories by kind, links, documents. */
export interface BankFigures {
  facts: number
  links: number
  documents: number
  /** Memories by kind, in the 2.0 names. */
  kinds: { fact: number; event: number; learned: number }
}

/** The figures of one bank from `/banks/{id}/stats`. */
export function toBankFigures(raw: unknown): BankFigures {
  const o = obj(raw)
  const by = obj(o.nodes_by_fact_type)
  return {
    facts: num(o.total_nodes),
    links: num(o.total_links),
    documents: num(o.total_documents),
    kinds: { fact: num(by.world), event: num(by.experience), learned: num(by.observation) },
  }
}

/** The figures of one bank. Shares its cache entry with the bank list's own read. */
export function useBankFigures(bank: string): AreaQuery<BankFigures> {
  const q = useQuery<BankFigures, Error>({
    queryKey: [...BANKS_KEY, 'stats', bank, 'figures'],
    queryFn: async () => toBankFigures(await api<unknown>(MEM.bankStats(bank))),
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

/** One day of writing: how many memories of each kind were written. */
export interface DayBucket {
  /** The day, as an ISO date or time. */
  time: string
  fact: number
  event: number
  learned: number
}

/** The last 30 days of writing in one bank, a bucket per day, oldest first. */
export function useBankDays(bank: string): AreaQuery<DayBucket[]> {
  const q = useQuery<DayBucket[], Error>({
    queryKey: ['memory', 'days', bank],
    queryFn: async () => {
      const raw = obj(await api<unknown>(MEM.bankTimeseries(bank, '30d')))
      return list(raw.buckets).map((b) => {
        const o = obj(b)
        return { time: str(o.time), fact: num(o.world), event: num(o.experience), learned: num(o.observation) }
      })
    },
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

/** One tag of a bank and how many memories carry it. */
export interface BankTag {
  tag: string
  count: number
}

/** The tags of one bank, most used first. `visibility:*` only routes the engine, so it stays out. */
export function useBankTags(bank: string): AreaQuery<BankTag[]> {
  const q = useQuery<BankTag[], Error>({
    queryKey: ['memory', 'tags', bank],
    queryFn: async () =>
      list(obj(await api<unknown>(MEM.bankTags(bank))).items)
        .map((t) => ({ tag: str(obj(t).tag), count: num(obj(t).count) }))
        .filter((t) => t.tag !== '' && !t.tag.startsWith('visibility:'))
        .sort((a, b) => b.count - a.count || a.tag.localeCompare(b.tag)),
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

/** A document the memories of a bank were extracted from. */
export interface BankDocument {
  id: string
  created_at: string
  /** How many memories were extracted from it. */
  memories: number
}

/** The documents of one bank, newest first as the engine lists them. */
export function useBankDocuments(bank: string): AreaQuery<BankDocument[]> {
  const q = useQuery<BankDocument[], Error>({
    queryKey: ['memory', 'documents', bank],
    queryFn: async () => {
      const raw = obj(await api<unknown>(MEM.bankDocuments(bank, 50)))
      return list(raw.items).map((d) => {
        const o = obj(d)
        return { id: str(o.id), created_at: str(o.created_at), memories: num(o.memory_unit_count) }
      })
    },
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

/** Extract one document again. */
export function useReprocessDocument(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(
    async (d) => {
      await api(MEM.documentReprocess(d.bank, d.id), { method: 'POST', body: {} })
    },
    [['memory', 'documents']],
  )
}

/** Ask a bank a question; the engine answers from what the bank holds. */
export function useReflect(): MemoryMutation<{ bank: string; question: string }, string> {
  return useMemoryMutation<{ bank: string; question: string }, string>(
    async (r) => {
      const raw = obj(await api<unknown>(MEM.bankReflect(r.bank), { method: 'POST', body: { query: r.question } }))
      return str(raw.text)
    },
    [],
  )
}

/** One change to a consolidation summary: `previous_text` is what it said before, `new_source_memory_ids` what the change added. */
export interface HistoryEntry {
  when: string
  /** What the summary said before this change; empty on its first write. */
  before: string
  /** The memories this change added to it. */
  added: number
}

/** The edit history of a `learned` memory. A fact or event has none: the engine answers an empty list. */
export function useMemoryHistory(bank: string, id: string, enabled: boolean): AreaQuery<HistoryEntry[]> {
  return useAreaQuery<HistoryEntry[]>(['memory', 'history', bank, id], MEM.bankMemoryHistory(bank, id), {
    enabled,
    select: (raw): HistoryEntry[] =>
      (Array.isArray(raw) ? raw : []).map((e) => {
        const o = obj(e)
        return {
          when: str(o.changed_at),
          before: str(o.previous_text),
          added: list(o.new_source_memory_ids).length,
        }
      }),
  })
}

export type LinkType = 'entity' | 'semantic' | 'temporal' | 'caused_by'
export const LINK_TYPES: readonly LinkType[] = ['entity', 'semantic', 'temporal', 'caused_by']

export interface GraphNodeData {
  id: string
  text: string
  date: string
}

export interface GraphEdgeData {
  a: string
  b: string
  type: LinkType
  /** The shared name behind an `entity` link. */
  entity: string
}

export interface BankGraph {
  nodes: GraphNodeData[]
  edges: GraphEdgeData[]
  /** Memories in the bank that the slice leaves out. */
  more: number
}

/** The engine names a cause link `causes`, `caused_by` or `causal`; the picture has one word for it. */
function linkType(raw: string): LinkType | null {
  if (raw === 'entity' || raw === 'semantic' || raw === 'temporal') return raw
  if (raw === 'caused_by' || raw === 'causes' || raw === 'causal') return 'caused_by'
  return null
}

/** The slice of one bank's graph the Graph view draws. `data` wraps each node and edge as the engine sends them. */
export function toBankGraph(raw: unknown): BankGraph {
  const o = obj(raw)
  const nodes = list(o.nodes).map((n) => {
    const d = obj(obj(n).data ?? n)
    return { id: str(d.id), text: str(d.text) || str(d.label), date: str(d.date) }
  })
  const ids = new Set(nodes.map((n) => n.id))
  const edges: GraphEdgeData[] = []
  for (const e of list(o.edges)) {
    const d = obj(obj(e).data ?? e)
    const type = linkType(str(d.linkType) || str(d.type))
    const a = str(d.source)
    const b = str(d.target)
    if (type && a !== b && ids.has(a) && ids.has(b)) edges.push({ a, b, type, entity: str(d.entityName) })
  }
  return { nodes, edges, more: Math.max(0, num(o.total_units) - nodes.length) }
}

/** The graph of one bank, newest memories first. Off until the Graph view opens. */
export function useBankGraph(bank: string, enabled: boolean): AreaQuery<BankGraph> {
  return useAreaQuery<BankGraph>(['memory', 'graph', bank], `${MEM.bankSubgraph(bank)}?kind=memories&mode=top&top_k=80&limit=80`, {
    enabled,
    select: toBankGraph,
  })
}
