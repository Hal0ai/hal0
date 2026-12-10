import { V2 } from '../../api/v2/endpoints'
import type { Agent, ApprovalRequest, Bank, Install, MemoryItem, Project, Run, Session } from '../../api/v2/types'
import { handlers as activity } from './activity'
import { bodyProblems } from './bodies'
import { handlers as agents } from './agents'
import { handlers as board } from './board'
import { handlers as chat } from './chat'
import { handlers as memory } from './memory'
import { handlers as runs } from './runs'
import { handlers as settings } from './settings'
import { handlers as image } from './image'
import { handlers as slots } from './slots'
import { AGENTS, BANKS, INSTALLS, MEMORIES, MERGE, PLUGIN_HEALTH, PROJECTS, RUNS, SESSIONS } from './fixtures'

export type MockVariant = 'default' | 'long' | 'empty' | 'ic-live' | 'ic-ask' | 'ic-swap' | 'ic-manual' | 'ic-smart' | 'ic-escalated' | 'withdrawn'

export interface MockState {
  variant: MockVariant
  agents: Agent[]
  installs: Install[]
  projects: Project[]
  runs: Run[]
  banks: Bank[]
  memories: MemoryItem[]
  approvals: ApprovalRequest[]
  sessions: Session[]
  /** How the next started run begins: a test sets it to show a run that waits for its slot. */
  startAs?: { state: Run['state']; queue_reason?: string }
}

export interface MockReply {
  status: number
  body: unknown
}

export interface MockHandler {
  method: string
  path: RegExp
  reply(req: { url: URL; body: unknown }, state: MockState): MockReply
}

export const mockState = (variant: MockVariant = 'default'): MockState => {
  const empty = variant === 'empty'
  const projects = empty ? [] : structuredClone(PROJECTS)
  // The manual state is the project that merges by hand.
  if (variant === 'ic-manual') for (const p of projects) p.merge_mode = 'manual'
  return {
    variant,
    agents: empty ? [] : structuredClone(AGENTS),
    installs: empty ? [] : structuredClone(INSTALLS),
    projects,
    runs: empty ? [] : structuredClone(RUNS),
    banks: empty ? [] : structuredClone(BANKS),
    memories: empty ? [] : structuredClone(MEMORIES),
    approvals: [],
    sessions: empty ? [] : structuredClone(SESSIONS),
  }
}

const ok = (body: unknown): MockReply => ({ status: 200, body })
const missing = (): MockReply => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const seg = (m: RegExpMatchArray, i = 1) => decodeURIComponent(m[i])
const rx = (p: string) => new RegExp(`^${p.replace(/[.]/g, '\\.')}$`)
const asObj = (b: unknown) => (b && typeof b === 'object' ? (b as Record<string, unknown>) : {})

/** Reply for every route in the contract; areas override a route by listing a handler first. */
const core: MockHandler[] = []
const add = (method: string, path: RegExp, fn: (m: RegExpMatchArray, req: { url: URL; body: unknown }, s: MockState) => MockReply) => {
  core.push({ method, path, reply: (req, s) => fn(req.url.pathname.match(path) as RegExpMatchArray, req, s) })
}
const ID = '([^/]+)'

add('GET', rx(V2.agents), (_m, _r, s) => ok({ agents: s.agents }))
add('POST', rx(V2.agents), (_m, r, s) => {
  const a = { name: String(asObj(r.body).name ?? 'new'), kind: 'generic-mcp', created_at: new Date(0).toISOString(), grants: structuredClone(AGENTS[0].grants) } as Agent
  s.agents.push(a)
  return ok(a)
})
add('PATCH', new RegExp(`^/api/identity/agents/${ID}/grants$`), (m, r, s) => {
  const a = s.agents.find((x) => x.name === seg(m))
  if (!a) return missing()
  a.grants = { ...a.grants, ...asObj(r.body) } as Agent['grants']
  return ok(a)
})
add('GET', new RegExp(`^/api/identity/agents/${ID}/installs$`), (m, _r, s) => ok({ installs: s.installs.filter((i) => i.agent === seg(m)) }))
add('POST', new RegExp(`^/api/identity/agents/${ID}/installs$`), (m, _r, s) => {
  const i: Install = { ...INSTALLS[0], id: `inst-${s.installs.length + 1}`, agent: seg(m) }
  s.installs.push(i)
  return ok(i)
})
add('POST', new RegExp(`^/api/identity/installs/${ID}/revoke$`), (m, _r, s) => {
  const i = s.installs.find((x) => x.id === seg(m))
  if (!i) return missing()
  i.revoked_at = new Date(0).toISOString()
  return ok(i)
})
add('POST', new RegExp(`^/api/identity/installs/${ID}/rotate$`), (m, _r, s) => {
  const i = s.installs.find((x) => x.id === seg(m))
  return i ? ok({ ...i, fingerprint: 'f00d' }) : missing()
})
add('POST', rx(V2.memorySave), (_m, r, s) => {
  const item: MemoryItem = { ...MEMORIES[0], id: `mem-${s.memories.length + 1}`, text: String(asObj(r.body).text ?? '') }
  s.memories.push(item)
  return ok(item)
})
add('POST', rx(V2.memoryRecall), (_m, _r, s) => ok(s.memories))
add('GET', new RegExp(`^/api/memory2/${ID}$`), (m, _r, s) => {
  const x = s.memories.find((i) => i.id === seg(m))
  return x ? ok(x) : missing()
})
add('GET', rx(V2.banks), (_m, _r, s) => ok(s.banks))
add('PATCH', new RegExp(`^/api/memory/banks/${ID}$`), (m, r, s) => {
  const b = s.banks.find((x) => x.id === seg(m))
  if (!b) return missing()
  b.consolidation = Boolean(asObj(r.body).consolidation)
  return ok(b)
})
const PROJECT_FILES = [
  { path: 'README.md', size: 1204 },
  { path: 'docs/guide.md', size: 5310 },
  { path: 'src/index.ts', size: 880 },
]
add('GET', rx(V2.projects), (_m, _r, s) => ok({ projects: s.projects.map(({ name: _n, default_agent: _a, instructions: _i, ...row }) => row) }))
add('POST', rx(V2.projects), (_m, r, s) => {
  // The box names the project after its folder, and refuses one it already has (registry.py `register`).
  const path = String(asObj(r.body).path ?? '')
  const slug = (path.replace(/\/+$/, '').split('/').pop() ?? '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
  if (!slug) return { status: 400, body: { error: { code: 'bad_request', message: 'cannot derive a project slug' } } }
  if (s.projects.some((x) => x.slug === slug)) return { status: 409, body: { error: { code: 'conflict', message: `project already registered: ${slug}` } } }
  const p = { ...PROJECTS[0], slug, path } as Project
  s.projects.push(p)
  return ok(p)
})
add('PATCH', new RegExp(`^/api/projects/${ID}$`), (m, r, s) => {
  const p = s.projects.find((x) => x.slug === seg(m))
  if (!p) return missing()
  Object.assign(p, asObj(r.body))
  return ok(p)
})
add('DELETE', new RegExp(`^/api/projects/${ID}$`), (m, _r, s) => {
  const slug = seg(m)
  if (!s.projects.some((x) => x.slug === slug)) return missing()
  // The box refuses while a run in the project is unfinished (projects2.py `unregister_project`).
  if (s.runs.some((r) => r.project === slug && !['done', 'failed', 'cancelled'].includes(r.state))) {
    return { status: 409, body: { error: { code: 'project.runs_live', message: 'a run in this project is still going' } } }
  }
  s.projects = s.projects.filter((x) => x.slug !== slug)
  return ok({ slug, unregistered: true })
})
add('GET', new RegExp(`^/api/projects/${ID}/files$`), (m, _r, s) =>
  s.projects.some((x) => x.slug === seg(m))
    ? ok({ files: PROJECT_FILES, truncated: false })
    : missing(),
)
add('GET', new RegExp(`^/api/projects/${ID}/runs/${ID}/merge-request$`), () => ok(MERGE))
add('POST', new RegExp(`^/api/projects/${ID}/runs/${ID}/merge$`), () => ok({ sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' }))
add('POST', new RegExp(`^/api/projects/${ID}/runs/${ID}/decline$`), () => ok({ state: 'declined' }))
add('POST', new RegExp(`^/api/projects/${ID}/undo$`), () => ok({ undone: 'hal0/undo-1' }))
add('GET', rx(V2.runs), (_m, _r, s) => ok({ runs: s.runs }))
// The start route refuses any field it does not take (runs.py StartBody), so the mock does too.
const START_FIELDS = new Set(['agent', 'task', 'project', 'writes', 'plan_memory_id', 'continues', 'slot', 'files'])
add('POST', rx(V2.runs), (_m, r, s) => {
  const body = asObj(r.body)
  if (Object.keys(body).some((k) => !START_FIELDS.has(k))) {
    return { status: 422, body: { error: { code: 'validation_error', message: 'Invalid request' } } }
  }
  const agent = s.agents.find((a) => a.name === body.agent)
  if (typeof body.slot === 'string' && agent && body.slot !== agent.grants.default_slot && !agent.grants.slots.includes(body.slot)) {
    return { status: 400, body: { error: { code: 'run.slot_not_granted', message: `${agent.name} is not granted slot ${body.slot}` } } }
  }
  if (body.files !== undefined && !body.project) {
    return { status: 400, body: { error: { code: 'run.files_project', message: 'files need a project' } } }
  }
  const run: Run & { queue_reason?: string } = {
    ...RUNS[0],
    id: `run-${s.runs.length + 1}`,
    task: String(body.task ?? ''),
    ...(typeof body.slot === 'string' ? { slot: body.slot } : {}),
    ...(s.startAs ?? {}),
  }
  s.runs.push(run)
  return ok(run)
})
add('GET', new RegExp(`^/api/runs/${ID}$`), (m, _r, s) => {
  const r = s.runs.find((x) => x.id === seg(m))
  return r ? ok(r) : missing()
})
add('GET', new RegExp(`^/api/runs/${ID}/tree$`), (m, _r, s) => {
  const root = s.runs.find((x) => x.id === seg(m))
  return root ? ok({ ...root, children: s.runs.filter((x) => x.parent_id === root.id) }) : missing()
})
add('GET', new RegExp(`^/api/runs/${ID}/events$`), () => ok([]))
add('POST', new RegExp(`^/api/runs/${ID}/steer$`), () => ok({ ok: true }))
add('POST', new RegExp(`^/api/runs/${ID}/answer$`), () => ok({ ok: true }))
add('POST', new RegExp(`^/api/runs/${ID}/stop$`), (m, _r, s) => {
  const r = s.runs.find((x) => x.id === seg(m))
  if (r) r.state = 'cancelled'
  return ok({ ok: true })
})
// The top-bar bell reads these on every page: nothing waits, so it stays quiet.
add('GET', /^\/api\/agent\/approvals$/, () => ok({ approvals: [] }))
add('GET', /^\/api\/models\/pulls$/, () => ok([]))
add('GET', /^\/api\/updates\/state$/, () => ok({}))
add('GET', /^\/api\/updates\/slot-drift$/, () => ok({ count: 0, slots: [] }))
add('GET', new RegExp(`^/api/runs/${ID}/approvals$`), (_m, _r, s) => ok({ approvals: s.approvals }))
add('POST', new RegExp(`^/api/runs/approvals/${ID}$`), () => ok({ ok: true }))
add('GET', new RegExp(`^/api/agents/${ID}/plugin-health$`), (m) => ok({ ...PLUGIN_HEALTH, agent: seg(m) }))
add('GET', rx(V2.sessions), (_m, _r, s) => ok({ sessions: s.sessions }))
add('GET', new RegExp(`^/api/chat/sessions/${ID}$`), (m, _r, s) => {
  const x = s.sessions.find((i) => i.id === seg(m))
  return x ? ok({ session: x, turns: [] }) : missing()
})
add('PATCH', new RegExp(`^/api/chat/sessions/${ID}$`), (m, r, s) => {
  const x = s.sessions.find((i) => i.id === seg(m))
  if (!x) return missing()
  Object.assign(x, asObj(r.body))
  return ok(x)
})
add('DELETE', new RegExp(`^/api/chat/sessions/${ID}$`), (m, _r, s) => {
  s.sessions = s.sessions.filter((i) => i.id !== seg(m))
  return ok({ ok: true })
})

export const ALL_HANDLERS: MockHandler[] = [...image, ...slots, ...chat, ...agents, ...memory, ...board, ...activity, ...settings, ...runs, ...core]

/** The reply for a request, or null when no 2.0 route matches (the caller then reaches the network). */
export function resolveMock(method: string, url: string, body: unknown, state: MockState): MockReply | null {
  let u: URL
  try {
    u = new URL(url, 'http://box.example')
  } catch {
    return null
  }
  const m = method.toUpperCase()
  const h = ALL_HANDLERS.find((x) => x.method === m && x.path.test(u.pathname))
  const problems = h ? bodyProblems(m, u.pathname, body) : []
  if (problems.length) return { status: 422, body: { error: { code: 'validation_error', message: problems.join('; ') } } }
  return h ? h.reply({ url: u, body }, state) : null
}
