// Memory-area API adapter.
//
// The 2.0 route table (ui/src/api/v2/endpoints.ts) names the banks list and one
// bank. The other routes this area reads are declared here, each cited to the
// backend file that serves it, so the shared table stays one file per lane.
import { useCallback, useRef, useState } from 'react'
import { useMutation, useQueries, useQuery, useQueryClient, type QueryKey } from '@tanstack/react-query'
import { Hal0Error, api, isSignedOut } from '../client'
import { useAuthChallengeStore } from '../../stores/useAuthChallengeStore'
import { V2 } from './endpoints'
import { reasonFor, useAreaQuery, type AreaQuery } from './index'
import type { Agent, Bank, MemoryItem, SlotLike } from './types'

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
  /** Mental models of one bank. src/hal0/api/routes/memory_admin.py:1095 */
  mentalModels: (bank: string) => `/api/memory/banks/${enc(bank)}/mental-models`,
  /** One mental model. src/hal0/api/routes/memory_admin.py:1104 */
  mentalModel: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/mental-models/${enc(id)}`,
  /** Refresh one mental model. src/hal0/api/routes/memory_admin.py:1114 */
  mentalModelRefresh: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/mental-models/${enc(id)}/refresh`,
  /** The knowledge base tree of one bank. src/hal0/api/routes/memory_admin.py:1128 */
  knowledgeTree: (bank: string) => `/api/memory/banks/${enc(bank)}/knowledge-base/tree`,
  /** One knowledge page, read-only (a 1.x engine serves no edit, refresh or delete of a page). src/hal0/api/routes/memory_admin.py:1152 */
  knowledgePage: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/knowledge-base/pages/${enc(id)}`,
  /** Create one knowledge page. src/hal0/api/routes/memory_admin.py:1134 */
  knowledgePages: (bank: string) => `/api/memory/banks/${enc(bank)}/knowledge-base/pages`,
  /** The engine card. src/hal0/api/routes/memory_admin.py:199 */
  engine: '/api/memory/engine',
  /** The slot the engine runs on, and the slots it may use. src/hal0/api/routes/memory.py:510 */
  graphStatus: '/api/memory/graph/status',
  /** Set the slot the engine runs on. src/hal0/api/routes/memory.py:1045 */
  graph: '/api/memory/graph',
  /** The memory engine's lifecycle: start, stop, restart. src/hal0/api/routes/services.py:257 */
  serviceAction: (id: string) => `/api/services/${enc(id)}/action`,
  /** Wipe one bank; the gate wants the bank id echoed back. src/hal0/api/routes/memory_admin.py:739 */
  emptyBank: (bank: string) => `/api/memory/banks/${enc(bank)}/memories?confirm=${enc(bank)}`,
  /** The export of one bank. src/hal0/api/routes/memory_admin.py:1207 */
  exportBank: (bank: string) => `/api/memory/banks/${enc(bank)}/export`,
} as const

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
}

/** A knowledge page of a bank. */
export interface KnowledgePage {
  id: string
  title: string
  bank: string
  state: 'fresh' | 'stale'
  updated_at: string
  /** The mental model the page is generated from; refreshing the page refreshes that model. */
  model_id: string | null
}

/** A mental model: a standing answer agents read instead of searching. */
export interface MentalModel {
  id: string
  name: string
  bank: string
  on: boolean
  refreshed_at: string | null
  /** The engine reports newer memories than the model was built from (`is_stale`). */
  stale?: boolean
  /** The last refresh failed (`last_refresh_failed_at` is set). */
  refresh_failed?: boolean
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
  const inflight = useRef<Promise<TOut> | null>(null)
  const [error, setError] = useState<string | null>(null)
  const m = useMutation<TOut, Error, TBody>({ mutationFn: send })
  const { mutateAsync } = m
  const run = useCallback(
    (body: TBody): Promise<TOut> => {
      if (inflight.current) return inflight.current
      setError(null)
      const p = mutateAsync(body)
        .then(async (out) => {
          await Promise.all(invalidate.map((k) => qc.invalidateQueries({ queryKey: k })))
          return out
        })
        .catch((e: unknown) => {
          if (isSignedOut(e)) useAuthChallengeStore.getState().prompt()
          setError(e instanceof Error ? e.message : String(e))
          throw e
        })
        .finally(() => {
          inflight.current = null
        })
      inflight.current = p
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

/** The memories of one bank. */
export function useMemoryItems(bank: string): AreaQuery<MemoryItem[]> {
  const q = useAreaQuery<unknown>(['memory', 'memories', bank], MEM.bankMemories(bank))
  if (q.status !== 'ok') return q
  const rows = Array.isArray(q.data) ? q.data : list(obj(q.data).items)
  return { status: 'ok', data: rows.map((r) => toMemoryItem(r, bank)) }
}

/** One memory, or nothing when no memory is selected. */
export function useMemoryItem(id: string | null): AreaQuery<MemoryItem> {
  const q = useQuery<MemoryItem, Error>({
    queryKey: ['memory', 'item', id],
    queryFn: async () => {
      try {
        return toMemoryItem(await api<unknown>(V2.memory(id as string)))
      } catch (e) {
        if (isSignedOut(e)) useAuthChallengeStore.getState().prompt()
        throw e
      }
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

/** The knowledge pages of one bank. */
export function useKnowledgePages(bank: string): AreaQuery<KnowledgePage[]> {
  const q = useAreaQuery<unknown>(['memory', 'knowledge', bank], MEM.knowledgeTree(bank))
  if (q.status !== 'ok') return q
  const rows = Array.isArray(q.data) ? q.data : list(obj(q.data).pages)
  return {
    status: 'ok',
    data: rows.map((r) => {
      const o = obj(r)
      return {
        id: str(o.id),
        title: str(o.title) || str(o.name),
        bank: str(o.bank) || bank,
        state: o.state === 'stale' ? 'stale' : 'fresh',
        updated_at: str(o.updated_at),
        model_id: str(o.mental_model_id) || null,
      }
    }),
  }
}

/** One knowledge page with its text. */
export function useKnowledgePage(bank: string, id: string): AreaQuery<{ title: string; content: string }> {
  const q = useAreaQuery<unknown>(['memory', 'knowledge-page', bank, id], MEM.knowledgePage(bank, id))
  if (q.status !== 'ok') return q
  const o = obj(q.data)
  return { status: 'ok', data: { title: str(o.title) || str(o.name), content: str(o.content) || str(o.text) } }
}

export interface NewPage {
  bank: string
  title: string
}

/** Create one knowledge page. */
export function useNewKnowledgePage(): MemoryMutation<NewPage, void> {
  return useMemoryMutation<NewPage, void>(
    async (p) => {
      await api(MEM.knowledgePages(p.bank), { method: 'POST', body: { title: p.title } })
    },
    [['memory', 'knowledge']],
  )
}

/** One mental model as the engine lists it: `is_stale` and `last_refreshed_at` are the engine's own fields. */
export function toMentalModel(raw: unknown, bank: string): MentalModel {
  const o = obj(raw)
  const refreshed = typeof o.last_refreshed_at === 'string' ? o.last_refreshed_at : typeof o.refreshed_at === 'string' ? o.refreshed_at : null
  return {
    id: str(o.id),
    name: str(o.name),
    bank: str(o.bank) || bank,
    on: o.on !== false,
    refreshed_at: refreshed,
    stale: o.is_stale === true,
    refresh_failed: Boolean(o.last_refresh_failed_at),
  }
}

const modelRows = (raw: unknown): unknown[] => (Array.isArray(raw) ? raw : list(obj(raw).items))

/** The mental models of one bank. */
export function useMentalModels(bank: string): AreaQuery<MentalModel[]> {
  const q = useAreaQuery<unknown>(['memory', 'models', bank], MEM.mentalModels(bank))
  if (q.status !== 'ok') return q
  return { status: 'ok', data: modelRows(q.data).map((r) => toMentalModel(r, bank)) }
}

/** The mental models of every bank given, for the overview's stale-model issue. A bank whose list cannot be read adds none. */
export function useAllMentalModels(banks: BankRow[]): MentalModel[] {
  const results = useQueries({
    queries: banks.map((b) => ({
      queryKey: ['memory', 'models', b.id, 'overview'],
      queryFn: () => api<unknown>(MEM.mentalModels(b.id)),
      retry: false,
    })),
  })
  return results.flatMap((r, i) => (r.data === undefined ? [] : modelRows(r.data).map((m) => toMentalModel(m, banks[i].id))))
}

export interface ModelToggle {
  bank: string
  id: string
  on: boolean
}

/** Turn one mental model on or off. */
export function useToggleMentalModel(): MemoryMutation<ModelToggle, void> {
  return useMemoryMutation<ModelToggle, void>(
    async (t) => {
      await api(MEM.mentalModel(t.bank, t.id), { method: 'PATCH', body: { on: t.on } })
    },
    [['memory', 'models']],
  )
}

export interface ModelEdit {
  bank: string
  id: string
  name: string
}

/** Rename one mental model. */
export function useEditMentalModel(): MemoryMutation<ModelEdit, void> {
  return useMemoryMutation<ModelEdit, void>(
    async (t) => {
      await api(MEM.mentalModel(t.bank, t.id), { method: 'PATCH', body: { name: t.name } })
    },
    [['memory', 'models']],
  )
}

/** Delete one mental model. */
export function useDeleteMentalModel(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(
    async (t) => {
      await api(MEM.mentalModel(t.bank, t.id), { method: 'DELETE' })
    },
    [['memory', 'models'], ['memory', 'knowledge']],
  )
}

/** Refresh one mental model now. */
export function useRefreshMentalModel(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(
    async (t) => {
      await api(MEM.mentalModelRefresh(t.bank, t.id), { method: 'POST', body: {} })
    },
    [['memory', 'models']],
  )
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
    },
  }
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
/** The route of one bank's operations; `retry` runs a failed one again. src/hal0/api/routes/memory_admin.py:1166,1187 */
const operations = (bank: string) => `/api/memory/banks/${enc(bank)}/operations`

/** Run every failed write of one bank again. Returns how many were sent. */
export function useRetryFailedOperations(): MemoryMutation<{ bank: string }, number> {
  return useMemoryMutation<{ bank: string }, number>(
    async (t) => {
      const raw = await api<unknown>(`${operations(t.bank)}?status=failed&limit=100`)
      const ids = list(obj(raw).operations).map((o) => str(obj(o).id) || str(obj(o).operation_id)).filter(Boolean)
      for (const id of ids) await api(`${operations(t.bank)}/${enc(id)}/retry`, { method: 'POST', body: {} })
      return ids.length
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

/** Save one memory the operator wrote. */
export function useAddMemory(): MemoryMutation<{ bank: string; text: string }, void> {
  return useMemoryMutation<{ bank: string; text: string }, void>(
    async (m) => {
      await api(V2.memorySave, { method: 'POST', body: { text: m.text, private: m.bank.startsWith('hal0:agent:') } })
    },
    [['memory', 'memories']],
  )
}

/** Delete one memory. */
export function useDeleteMemory(): MemoryMutation<{ bank: string; id: string }, void> {
  return useMemoryMutation<{ bank: string; id: string }, void>(
    async (m) => {
      await api(MEM.bankMemory(m.bank, m.id), { method: 'DELETE' })
    },
    [['memory', 'memories']],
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
        if (isSignedOut(e)) useAuthChallengeStore.getState().prompt()
        throw e
      }
    },
  })
  if (res.isError) return { status: 'unavailable', reason: reasonFor(res.error), retry: () => void res.refetch() }
  if (res.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: res.data }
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
