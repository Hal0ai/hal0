// Handlers for the agents area. The routes mirror the backend lane A routes
// (src/hal0/api/routes/agents2.py): the lists arrive in an envelope, the generic key arrives once
// with the backend's warning, and the slot list is the kept 1.x route (src/hal0/api/routes/slots.py).
// The long variant is the same routes with long values; the mock state picks it.
import type { Agent, Install, PluginHealth, SlotLike } from '../../api/v2/types'
import { AGENTS } from './fixtures'
import type { MockHandler, MockState } from './handlers'

const ID = '([^/]+)'
const rx = (p: string) => new RegExp(`^${p.replace(/[.]/g, '\\.')}$`)
const ok = (body: unknown) => ({ status: 200, body })
const notFound = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const seg = (m: RegExpMatchArray, i = 1) => decodeURIComponent(m[i])
const asObj = (b: unknown) => (b && typeof b === 'object' ? (b as Record<string, unknown>) : {})

const AGENTS_PATH = rx('/api/identity/agents')
const GRANTS_PATH = new RegExp(`^/api/identity/agents/${ID}/grants$`)
const INSTALLS_PATH = new RegExp(`^/api/identity/agents/${ID}/installs$`)
const HEALTH_PATH = new RegExp(`^/api/agents/${ID}/plugin-health$`)
const INSTRUCTIONS_PATH = new RegExp(`^/api/identity/agents/${ID}/instructions$`)
const REVOKE_PATH = new RegExp(`^/api/identity/installs/${ID}/revoke$`)
const ROTATE_PATH = new RegExp(`^/api/identity/installs/${ID}/rotate$`)
const SLOTS_PATH = rx('/api/slots')

const nameOf = (path: RegExp, pathname: string) => seg(pathname.match(path) as RegExpMatchArray)

/** The backend's warning on the generic key (src/hal0/api/routes/agents2.py:26). */
export const KEY_WARNING = 'shown once; less safe than sign-in'

const T = '2026-12-08T09:00:00Z'

/** Installs the sample data does not carry: a stale one, a revoked one, one without hooks. */
const DEMO_INSTALLS: Install[] = [
  { id: 'inst-3', agent: 'claude-code', label: 'ci job', created_at: T, last_seen: null, revoked_at: null, memory_mode: 'tools-only', via: 'signin', has_model_key: false, fingerprint: 'e4c7', headless: true },
  { id: 'inst-4', agent: 'claude-code', label: 'old workstation', created_at: '2026-03-02T09:00:00Z', last_seen: '2026-03-04T09:00:00Z', revoked_at: null, memory_mode: 'hooks', via: 'signin', has_model_key: false, fingerprint: '2b58', headless: false },
  { id: 'inst-5', agent: 'claude-code', label: 'retired box', created_at: '2026-01-04T09:00:00Z', last_seen: '2026-01-06T09:00:00Z', revoked_at: '2026-02-01T09:00:00Z', memory_mode: 'hooks', via: 'plugin', has_model_key: true, fingerprint: '96d1', headless: false },
]

const instructions = new Map<string, string>()

const SLOTS: SlotLike[] = [
  { name: 'agent', type: 'llm', group: 'chat', device: 'cuda', model: 'qwen3-8b', state: 'ready', metrics: {} },
  { name: 'code', type: 'llm', group: 'chat', device: 'vulkan', model: 'qwen3-coder-30b-a3b', state: 'ready', metrics: {} },
  { name: 'img', type: 'image', group: 'img', device: 'cuda', model: 'flux.1-dev', state: 'ready', metrics: {} },
  { name: 'fast', type: 'llm', group: 'chat', device: 'cpu', model: 'qwen3-4b', state: 'ready', metrics: {} },
  { name: 'scratch', type: 'llm', group: 'chat', device: 'cpu', model: 'qwen3-1.7b', state: 'stopped', metrics: {} },
  { name: 'stt', type: 'transcription', group: 'voice', device: 'cuda', model: 'whisper-large-v3', state: 'ready', metrics: {} },
  { name: 'tts', type: 'tts', group: 'voice', device: 'cuda', model: 'kokoro-82m', state: 'ready', metrics: {} },
  { name: 'embed', type: 'embedding', group: 'embed', device: 'cuda', model: 'bge-m3', state: 'ready', metrics: {} },
  { name: 'rerank', type: 'reranking', group: 'embed', device: 'cuda', model: 'bge-reranker-v2-m3', state: 'ready', metrics: {} },
]

/** Long values: a 32 character agent name, long labels, long model names. */
const LONG_AGENT_NAME = 'abcdefghijklmnopqrstuvwxyz012345'
const LONG_AGENTS: Agent[] = [
  {
    ...AGENTS[0],
    name: LONG_AGENT_NAME,
    created_at: '2026-01-02T03:04:05Z',
    grants: {
      ...AGENTS[0].grants,
      slots: ['agent', 'code', 'img', 'fast', 'scratch'],
      default_slot: 'agent',
      tools: ['hal0-admin', 'hal0-memory', 'hal0-agents', 'web', 'files', 'terminal'],
    },
  },
  { ...AGENTS[1], name: 'zyxwvutsrqponmlkjihgfedcba987654' },
]
const LONG_INSTALLS: Install[] = [
  { id: 'inst-long-1', agent: LONG_AGENT_NAME, label: 'a very long install label for the grid', created_at: T, last_seen: '2026-12-08T11:40:00Z', revoked_at: null, memory_mode: 'hooks', via: 'signin', has_model_key: true, fingerprint: 'a1b2c3d4', headless: false },
  { id: 'inst-long-2', agent: LONG_AGENT_NAME, label: 'another long install label that keeps going', created_at: T, last_seen: null, revoked_at: null, memory_mode: 'tools-only', via: 'key', has_model_key: false, fingerprint: 'b2c3d4e5', headless: true },
]
const LONG_SLOTS: SlotLike[] = SLOTS.map((s) => ({ ...s, model: `${s.model}-with-a-very-long-model-name` }))

/** The installs of one agent, with the extra states the prototype shows. */
function installsFor(s: MockState, agent: string): Install[] {
  for (const demo of DEMO_INSTALLS) {
    if (!s.installs.some((x) => x.id === demo.id)) s.installs.push(structuredClone(demo))
  }
  return s.installs.filter((i) => i.agent === agent)
}

const healthFor = (agent: string) => {
  const pieces: PluginHealth['pieces'] =
    agent === 'builder'
      ? { provider: 'ok', memory: 'degraded', map: 'ok', runs: 'ok', events: 'ok' }
      : { provider: 'ok', memory: 'ok', map: 'ok', runs: 'ok', events: 'ok' }
  // scout loaded before hal0 answered: it has no operator tools yet.
  return agent === 'scout' ? { agent, pieces, granted_tools: 'not_listed' as const } : { agent, pieces }
}

let personaText = 'Be brief. Ask before you change anything.'
let approvalMode = 'manual'

const base: MockHandler[] = [
  { method: 'GET', path: AGENTS_PATH, reply: (_r, s) => ok({ agents: s.agents }) },
  {
    method: 'POST',
    path: AGENTS_PATH,
    reply: (r, s) => {
      const body = asObj(r.body)
      const agent: Agent = {
        name: String(body.name ?? 'new-agent'),
        kind: (body.kind as Agent['kind']) ?? 'generic-mcp',
        created_at: new Date(0).toISOString(),
        grants: { slots: [], default_slot: '', shared: 'none', private_read: false, private_write: false, tools: [], may_run: [] },
      }
      s.agents.push(agent)
      return ok(agent)
    },
  },
  {
    method: 'GET',
    path: INSTRUCTIONS_PATH,
    reply: (req) => {
      const name = nameOf(INSTRUCTIONS_PATH, req.url.pathname)
      return ok({ name, text: instructions.get(name) ?? '', cap_bytes: 16000 })
    },
  },
  {
    method: 'PUT',
    path: INSTRUCTIONS_PATH,
    reply: (req) => {
      const name = nameOf(INSTRUCTIONS_PATH, req.url.pathname)
      const text = String(asObj(req.body).text ?? '')
      instructions.set(name, text)
      return ok({ name, bytes: new TextEncoder().encode(text).length })
    },
  },
  {
    method: 'POST',
    path: rx('/api/identity/agents/hermes-profile'),
    reply: (r, s) => {
      const body = asObj(r.body)
      const name = String(body.name ?? '')
      if (s.agents.some((a) => a.name === name)) return { status: 409, body: { error: { code: 'agent.exists', message: `agent already exists: ${name}` } } }
      const slot = String(body.slot ?? 'agent')
      const agent: Agent = {
        name,
        kind: 'hermes-profile',
        created_at: new Date(0).toISOString(),
        grants: { slots: [slot], default_slot: slot, shared: 'none', private_read: false, private_write: false, tools: [], may_run: [] },
      }
      s.agents.push(agent)
      return ok(agent)
    },
  },
  {
    method: 'PATCH',
    path: GRANTS_PATH,
    reply: (req, s) => {
      const agent = s.agents.find((a) => a.name === nameOf(GRANTS_PATH, req.url.pathname))
      if (!agent) return notFound()
      agent.grants = { ...agent.grants, ...asObj(req.body) } as Agent['grants']
      return ok(agent)
    },
  },
  {
    method: 'GET',
    path: INSTALLS_PATH,
    reply: (req, s) => ok({ installs: installsFor(s, nameOf(INSTALLS_PATH, req.url.pathname)) }),
  },
  {
    method: 'POST',
    path: INSTALLS_PATH,
    reply: (req, s) => {
      const agent = nameOf(INSTALLS_PATH, req.url.pathname)
      const body = asObj(req.body)
      const install: Install = {
        id: `inst-${s.installs.length + 1}`,
        agent,
        label: String(body.label ?? 'install'),
        created_at: new Date(0).toISOString(),
        last_seen: null,
        revoked_at: null,
        memory_mode: (body.memory_mode as Install['memory_mode']) ?? 'tools-only',
        via: 'key',
        has_model_key: false,
        fingerprint: 'f00d',
        headless: false,
      }
      s.installs.push(install)
      return ok({ ...install, key: 'h0k_mock_key_value', warning: KEY_WARNING })
    },
  },
  {
    method: 'POST',
    path: REVOKE_PATH,
    reply: (req, s) => {
      const install = s.installs.find((i) => i.id === nameOf(REVOKE_PATH, req.url.pathname))
      if (!install) return notFound()
      install.revoked_at = new Date(0).toISOString()
      return ok(install)
    },
  },
  {
    method: 'POST',
    path: ROTATE_PATH,
    reply: (req, s) => {
      const install = s.installs.find((i) => i.id === nameOf(ROTATE_PATH, req.url.pathname))
      if (!install) return notFound()
      install.fingerprint = 'f00d'
      return ok({ ...install, key: 'h0k_mock_key_value', warning: KEY_WARNING })
    },
  },
  {
    method: 'GET',
    path: HEALTH_PATH,
    reply: (req) => ok(healthFor(nameOf(HEALTH_PATH, req.url.pathname))),
  },
  { method: 'GET', path: SLOTS_PATH, reply: () => ok(SLOTS) },
  { method: 'POST', path: /^\/api\/agents\/[^/]+\/restart$/, reply: () => ok({ agent_id: 'hermes', unit: 'hermes.service', status: 'restarted', detail: '' }) },
  { method: 'POST', path: /^\/api\/agents\/[^/]+\/gateway\/restart$/, reply: () => ok({ agent_id: 'hermes', unit: 'hermes-gateway.service', status: 'restarted', detail: '' }) },
  { method: 'POST', path: /^\/api\/agents\/[^/]+\/repair$/, reply: () => ({ status: 202, body: { id: 'job-1', state: 'queued' } }) },
  {
    method: 'GET',
    path: /^\/api\/agents\/[^/]+\/overview$/,
    reply: () => ok({ installed: true, phase: 'serving', degraded: [], pin: { ref: 'v2026.12' }, commands: { install: 'sudo hal0 agent install hermes' }, approvals: { mode: approvalMode, in_sync: true, pending: 0 } }),
  },
  { method: 'GET', path: /^\/api\/agents\/[^/]+\/personas$/, reply: () => ok({ agent_id: 'hermes', active: 'default', personas: [{ id: 'default', active: true }] }) },
  { method: 'GET', path: /^\/api\/agents\/[^/]+\/personas\/[^/]+$/, reply: () => ok({ id: 'default', active: true, system_prompt: personaText }) },
  {
    method: 'PUT',
    path: /^\/api\/agents\/[^/]+\/personas\/[^/]+$/,
    reply: (req) => {
      personaText = String(asObj(req.body).system_prompt ?? '')
      return ok({ id: 'default', active: true, system_prompt: personaText })
    },
  },
  {
    method: 'GET',
    path: /^\/api\/agents\/[^/]+\/command-approvals$/,
    reply: () => ok({ agent_id: 'hermes', mode: approvalMode, effective: approvalMode, source: 'setting', default: 'smart', allowed: ['smart', 'manual'], rendered: approvalMode, in_sync: true }),
  },
  {
    method: 'PUT',
    path: /^\/api\/agents\/[^/]+\/command-approvals$/,
    reply: (req) => {
      approvalMode = String(asObj(req.body).mode)
      return ok({ changed: true, mode: approvalMode, restart: 'restarted' })
    },
  },
]

/** The same routes with long values. The mock state picks them for the long variant. */
export const long: MockHandler[] = [
  { method: 'GET', path: AGENTS_PATH, reply: () => ok({ agents: LONG_AGENTS }) },
  { method: 'GET', path: SLOTS_PATH, reply: () => ok(LONG_SLOTS) },
  {
    method: 'GET',
    path: INSTALLS_PATH,
    reply: (req) => ok({ installs: LONG_INSTALLS.filter((i) => i.agent === nameOf(INSTALLS_PATH, req.url.pathname)) }),
  },
]

const routeOf = (h: MockHandler) => `${h.method} ${h.path.source}`

/** Every route, with the long variant served when the mock state asks for it. */
export const handlers: MockHandler[] = base.map((h) => ({
  ...h,
  reply: (req: { url: URL; body: unknown }, s: MockState) => {
    if (s.variant !== 'long') return h.reply(req, s)
    const longHandler = long.find((x) => routeOf(x) === routeOf(h))
    return longHandler ? longHandler.reply(req, s) : h.reply(req, s)
  },
}))
