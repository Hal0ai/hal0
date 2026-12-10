// Agent and install hooks for the 2.0 Agents area.
//
// Routes come from the shared contract (./endpoints.ts). The response shapes come from the
// merged backend lane A routes: src/hal0/api/routes/agents2.py:120 and :149 wrap the lists in
// {"agents": [...]} and {"installs": [...]}, so the readers below accept both that envelope and
// a bare list. The generic key is returned once, by the add and rotate routes
// (src/hal0/api/routes/agents2.py:157-176, :186-201); it is never written to the query cache.
import { useCallback } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Hal0Error, api } from '../client'
import { ENDPOINTS } from '../endpoints'
import { V2 } from './endpoints'
import { areaKey, reasonFor, unwrapRoute, useAreaMutation, useAreaQuery, type AreaQuery } from './index'
import type { Agent, AgentKind, Grants, Install, PluginHealth, SlotLike } from './types'

/** The backend rule for an agent name (src/hal0/identity/records.py:32). */
export const AGENT_NAME_PATTERN = /^[a-z][a-z0-9-]{0,31}$/

export function validAgentName(s: string): boolean {
  return AGENT_NAME_PATTERN.test(s)
}

const DAY_MS = 24 * 60 * 60 * 1000
const STALE_DAYS = 90

/** An install nobody has used for 90 days. A revoked install is never stale. */
export function isStale(i: Install, now: Date): boolean {
  if (i.revoked_at) return false
  const last = Date.parse(i.last_seen ?? i.created_at)
  if (!Number.isFinite(last)) return false
  return now.getTime() - last >= STALE_DAYS * DAY_MS
}

/** A list, or the list inside the backend's envelope. */
function list<T>(data: T[] | Record<string, T[]>, key: string): T[] {
  if (Array.isArray(data)) return data
  const inner = data?.[key]
  return Array.isArray(inner) ? inner : []
}

export function useAgents(): AreaQuery<Agent[]> {
  const q = useAreaQuery<Agent[]>(['agents'], V2.agents)
  if (q.status !== 'ok') return q
  return { status: 'ok', data: list(q.data, 'agents') }
}

export function useCreateAgent() {
  return useAreaMutation<{ name: string; kind: AgentKind }, Agent>('POST', () => V2.agents, {
    invalidate: [['agents']],
  })
}

/** Makes a Hermes profile and its agent record. The body is the name and the slot; nothing else is sent. */
export function useCreateHermesProfile() {
  return useAreaMutation<{ name: string; slot: string }, Agent>('POST', () => V2.hermesProfile, {
    invalidate: [['agents']],
  })
}

export function usePatchGrants(name: string) {
  return useAreaMutation<Grants, Agent>('PATCH', () => V2.agentGrants(name), { invalidate: [['agents']] })
}

/** Grants of whichever agent the page names at call time (the chat page switches agent without remounting). */
export function usePatchAgentGrants() {
  return useAreaMutation<{ name: string; grants: Grants }, Agent>('PATCH', (b) => V2.agentGrants(b.name), {
    invalidate: [['agents'], ['chat', 'agents']],
    body: (b) => b.grants,
  })
}

export function useInstalls(name: string): AreaQuery<Install[]> {
  const q = useAreaQuery<Install[]>(['installs', name], V2.installs(name))
  if (q.status !== 'ok') return q
  return { status: 'ok', data: list(q.data, 'installs') }
}

/** The key is shown once. It travels in the return value and nowhere else. */
export interface KeyOnce {
  install: Install
  key: string
  warning: string
}

type InstallWithKey = Install & { key: string; warning: string }

function splitKey(raw: InstallWithKey): KeyOnce {
  const { key, warning, ...install } = raw
  return { install: install as Install, key, warning }
}

export function useAddInstall(name: string) {
  const qc = useQueryClient()
  const m = useMutation<KeyOnce, Error, { label: string; memory_mode: 'hooks' | 'tools-only' }>({
    mutationFn: async (body) => splitKey(await api<InstallWithKey>(V2.installs(name), { method: 'POST', body })),
  })
  const { mutateAsync } = m
  const run = useCallback(
    async (body: { label: string; memory_mode: 'hooks' | 'tools-only' }): Promise<KeyOnce> => {
      const out = await mutateAsync(body)
      await qc.invalidateQueries({ queryKey: ['installs', name] })
      // The key rests in the caller's hands only; the mutation cache is emptied.
      m.reset()
      return out
    },
    [mutateAsync, m, qc, name],
  )
  return { run, pending: m.isPending, error: m.error ? m.error.message : null }
}

export function useRevokeInstall(name: string) {
  return useAreaMutation<{ id: string }, Install>('POST', (b) => V2.installRevoke(b.id), {
    invalidate: [['installs', name]],
  })
}

/** Rotating shows the key once, like adding does. */
export function useRotateInstall(name: string) {
  const qc = useQueryClient()
  const m = useMutation<KeyOnce, Error, { id: string }>({
    mutationFn: async ({ id }) => splitKey(await api<InstallWithKey>(V2.installRotate(id), { method: 'POST' })),
  })
  const { mutateAsync } = m
  const run = useCallback(
    async (body: { id: string }): Promise<KeyOnce> => {
      const out = await mutateAsync(body)
      await qc.invalidateQueries({ queryKey: ['installs', name] })
      m.reset()
      return out
    },
    [mutateAsync, m, qc, name],
  )
  return { run, pending: m.isPending, error: m.error ? m.error.message : null }
}

/** How long one plugin health read is reused before another is asked for (#4639). */
export const PLUGIN_HEALTH_STALE_MS = 30_000

/**
 * What the agent's plugin last reported. The route answers 404 until it reports; that is "not
 * reported yet", an answer kept like any other for a while, so a card does not ask again on
 * every mount. It reads as unavailable to the callers, who show no report.
 */
export function usePluginHealth(name: string): AreaQuery<PluginHealth> {
  const q = useQuery<PluginHealth | null, Error>({
    queryKey: areaKey(['plugin-health', name]),
    queryFn: async () => {
      try {
        return unwrapRoute(V2.pluginHealth(name), await api<unknown>(V2.pluginHealth(name))) as PluginHealth
      } catch (e) {
        if (e instanceof Hal0Error && e.status === 404) return null
        throw e
      }
    },
    staleTime: PLUGIN_HEALTH_STALE_MS,
    retry: false,
  })
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  if (q.data === null) return { status: 'unavailable', reason: 'The plugin has not reported yet.', retry: () => void q.refetch() }
  return { status: 'ok', data: q.data }
}

/** The slots the grants drawer offers. Utility slots are features, never chat slots. */
export function useGrantSlots(): AreaQuery<SlotLike[]> {
  const q = useAreaQuery<SlotLike[] | { slots: SlotLike[] }>(['grant-slots'], ENDPOINTS.slots)
  if (q.status !== 'ok') return q
  // The box lists its own agents as synthetic rows; they are not slots anyone can be granted.
  return { status: 'ok', data: list(q.data, 'slots').filter((s) => !(s as { _synthetic?: boolean })._synthetic) }
}

/** The model a slot holds: `model` when loaded, else the model the profile binds (`model_id`, first of `models`). */
export function slotModel(slot: SlotLike): string {
  const o = slot as SlotLike & { models?: unknown[] }
  const named = (v: unknown) => (typeof v === 'string' && v ? v : '')
  return named(o.model) || named(o.model_id) || named(o.models?.[0])
}

const UTILITY_TYPES = new Set(['embedding', 'reranking', 'transcription', 'tts'])
const UTILITY_GROUPS = new Set(['embed', 'voice'])

/** Speech to text, text to speech, embeddings and reranking are features, not chat slots. */
export function isUtilitySlot(slot: SlotLike): boolean {
  const type = String(slot?.type ?? '').toLowerCase()
  const group = String(slot?.group ?? '').toLowerCase()
  return UTILITY_TYPES.has(type) || UTILITY_GROUPS.has(group)
}

/** The id the Hermes service routes know the Hermes install by (src/hal0/api/agents/personas.py:50). */
export const HERMES_SERVICE = 'hermes'

/** The command-approval modes; the backend list is `allowed` in the status (hermes_command_approvals.py:251). */
export type ApprovalMode = 'smart' | 'manual'

/** What the command-approvals route says: the setting, what is in effect, and whether Hermes agrees. */
export interface CommandApprovals {
  mode: string
  effective: string
  source: 'overrides' | 'setting' | 'default'
  allowed: string[]
  rendered: string | null
  in_sync: boolean | null
  default?: string
  invalid_value?: string | null
  seed_unreadable?: boolean
  seed_path?: string
  overrides_path?: string
}

export function useCommandApprovals(): AreaQuery<CommandApprovals> {
  return useAreaQuery<CommandApprovals>(['command-approvals'], V2.agentCommandApprovals(HERMES_SERVICE))
}

/** Set the mode. The backend re-renders Hermes's config and restarts it. */
export function useSetCommandApprovals() {
  return useAreaMutation<{ mode: string }, { changed?: boolean; restart?: string }>('PUT', () => V2.agentCommandApprovals(HERMES_SERVICE), {
    invalidate: [['command-approvals'], ['agents']],
  })
}

/** Restart the Hermes service. */
export function useRestartHermes() {
  return useAreaMutation<void, { status: string }>('POST', () => V2.agentRestart(HERMES_SERVICE), { invalidate: [['plugin-health']] })
}

/** Restart the messaging gateway of Hermes. */
export function useRestartGateway() {
  return useAreaMutation<void, { status: string }>('POST', () => V2.agentGatewayRestart(HERMES_SERVICE), { invalidate: [['plugin-health']] })
}

/** Queue a repair of Hermes; the answer is the queued job. */
export function useRepairHermes() {
  return useAreaMutation<void, { id?: string; state?: string }>('POST', () => V2.agentRepair(HERMES_SERVICE), { invalidate: [['plugin-health']] })
}

/** One reason the Hermes card is degraded: its name, a detail line and the fix it offers. */
export interface DegradedReason {
  reason: string
  detail?: string | null
  fix?: 'restart_gateway' | 'repair' | 'resync_approvals' | 'cli' | null
  command?: string | null
}

/** The slice of the Hermes overview the Agents page reads. */
export interface HermesOverview {
  installed?: boolean
  phase: string
  degraded: DegradedReason[]
  pin?: { ref?: string | null } | null
  commands?: { install?: string | null } | null
  approvals?: { mode?: string | null; effective?: string | null; in_sync?: boolean | null; pending?: number | null } | null
  provision?: { terminal_tool?: string | null } | null
}

export function useHermesOverview(): AreaQuery<HermesOverview> {
  return useAreaQuery<HermesOverview>(['hermes-overview'], V2.agentOverview(HERMES_SERVICE))
}

/** The id of the active persona, whose text is the agent's instructions. */
export function useActivePersona(): AreaQuery<{ active: string | null }> {
  return useAreaQuery<{ active: string | null }>(['hermes-persona-active'], V2.agentPersonas(HERMES_SERVICE))
}

export function useActivePersonaText(id: string | null): AreaQuery<{ id: string; system_prompt: string }> {
  return useAreaQuery<{ id: string; system_prompt: string }>(['hermes-persona', id ?? ''], V2.agentPersona(HERMES_SERVICE, id ?? ''), { enabled: id !== null })
}

/** Save the instructions of one persona. */
export function useSavePersonaText(id: string | null) {
  return useAreaMutation<{ system_prompt: string }, unknown>('PUT', () => V2.agentPersona(HERMES_SERVICE, id ?? ''), {
    invalidate: [['hermes-persona', id ?? '']],
  })
}

/** One profile's standing instructions (the text of its SOUL.md) and the size it may reach. */
export function useAgentInstructions(name: string): AreaQuery<{ name: string; text: string; cap_bytes: number }> {
  return useAreaQuery<{ name: string; text: string; cap_bytes: number }>(['agent-instructions', name], V2.agentInstructions(name))
}

/** Save one profile's instructions. */
export function useSaveAgentInstructions(name: string) {
  return useAreaMutation<{ text: string }, { name: string; bytes: number }>('PUT', () => V2.agentInstructions(name), {
    invalidate: [['agent-instructions', name]],
  })
}
