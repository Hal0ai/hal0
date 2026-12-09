import type { MockHandler, MockState } from './handlers'

// Sample data for the Board area (the Hermes kanban behind /api/board). Fictional names only.
// Shapes follow the plugin at the pinned Hermes and a live box.

const NOW = 1796789171

const task = (id: string, title: string, status: string, extra: Record<string, unknown> = {}) => ({
  id,
  title,
  body: '',
  status,
  assignee: null as string | null,
  priority: 0,
  tenant: null,
  created_at: NOW - 3600,
  comment_count: 0,
  link_counts: { parents: 0, children: 0 },
  progress: null,
  ...extra,
})

const SEED = [
  task('t_01', 'Write the release notes', 'triage'),
  task('t_02', 'Check the nightly image build', 'todo', { assignee: 'builder', priority: 2 }),
  task('t_03', 'Rotate the bridge key', 'ready', { assignee: 'ops' }),
  task('t_04', 'Index the docs folder', 'running', { assignee: 'builder', comment_count: 2, progress: { done: 1, total: 3 } }),
  task('t_05', 'Fix the sidebar overflow', 'blocked', { assignee: 'builder', block_reason: 'Waiting on a design call' }),
  task('t_06', 'Summarise last week', 'done', { assignee: 'hal0', result: 'Posted' }),
]

let tasks: ReturnType<typeof task>[] | null = null
const live = (s: MockState) => {
  if (s.variant === 'empty') return []
  tasks ??= structuredClone(SEED)
  return tasks
}

const COLUMNS = ['triage', 'todo', 'scheduled', 'ready', 'running', 'blocked', 'review', 'done']
const ok = (body: unknown) => ({ status: 200, body })
const missing = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const seg = (m: RegExpMatchArray, i = 1) => decodeURIComponent(m[i])
const asObj = (b: unknown) => (b && typeof b === 'object' ? (b as Record<string, unknown>) : {})

const H: MockHandler[] = []
const add = (method: string, path: RegExp, fn: (m: RegExpMatchArray, body: unknown, s: MockState) => { status: number; body: unknown }) => {
  H.push({ method, path, reply: (req, s) => fn(req.url.pathname.match(path) as RegExpMatchArray, req.body, s) })
}

add('GET', /^\/api\/board\/boards$/, (_m, _b, s) => {
  const t = live(s)
  return ok({ boards: [{ slug: 'default', name: 'Default', description: '', is_current: true, archived: false, total: t.length, counts: {} }], current: 'default' })
})
add('GET', /^\/api\/board\/board$/, (_m, _b, s) => {
  const t = live(s)
  return ok({ columns: COLUMNS.map((name) => ({ name, tasks: t.filter((x) => x.status === name) })), tenants: [], assignees: ['builder', 'hal0', 'ops'], latest_event_id: 1, now: NOW })
})
add('GET', /^\/api\/board\/tasks\/([^/]+)$/, (m, _b, s) => {
  const x = live(s).find((i) => i.id === seg(m))
  return x ? ok({ task: x, comments: x.comment_count ? [{ id: 1, author: 'builder', body: 'Started on this.', created_at: NOW - 600 }] : [], events: [], links: { parents: x.id === 't_04' ? ['t_02'] : [], children: [] }, runs: [] }) : missing()
})
add('GET', /^\/api\/board\/tasks\/([^/]+)\/log$/, () => ok({ task_id: 't', path: '/var/log/worker.log', exists: true, size_bytes: 30, content: 'indexing 12 files\ndone\n', truncated: false }))
add('POST', /^\/api\/board\/tasks\/([^/]+)\/comments$/, () => ok({ ok: true }))
add('POST', /^\/api\/board\/tasks\/([^/]+)\/reassign$/, (m, b, s) => {
  const x = live(s).find((i) => i.id === seg(m))
  if (!x) return missing()
  x.assignee = (asObj(b).profile as string) || null
  return ok({ ok: true, task_id: x.id, assignee: x.assignee })
})
add('POST', /^\/api\/board\/tasks\/([^/]+)\/reclaim$/, (m, _b, s) => {
  const x = live(s).find((i) => i.id === seg(m))
  if (!x) return missing()
  x.status = 'ready'
  return ok({ ok: true, task_id: x.id })
})
add('POST', /^\/api\/board\/tasks\/([^/]+)\/specify$/, (m) => ok({ ok: true, task_id: seg(m), reason: null, new_title: 'Specified task' }))
add('POST', /^\/api\/board\/tasks\/([^/]+)\/decompose$/, (m) => ok({ ok: true, task_id: seg(m), reason: null, fanout: 2, child_ids: ['t_90', 't_91'], new_title: null }))
add('POST', /^\/api\/board\/links$/, () => ok({ ok: true }))
add('DELETE', /^\/api\/board\/links$/, () => ok({ ok: true }))
add('PATCH', /^\/api\/board\/tasks\/([^/]+)$/, (m, b, s) => {
  const x = live(s).find((i) => i.id === seg(m))
  if (!x) return missing()
  Object.assign(x, asObj(b))
  return ok({ task: x })
})
add('POST', /^\/api\/board\/tasks$/, (_m, b, s) => {
  const t = live(s)
  const x = task(`t_${String(t.length + 1).padStart(2, '0')}`, String(asObj(b).title ?? 'New task'), String(asObj(b).status ?? 'todo'))
  t.push(x)
  return ok({ task: x })
})
add('DELETE', /^\/api\/board\/tasks\/([^/]+)$/, (m, _b, s) => {
  const t = live(s)
  const i = t.findIndex((x) => x.id === seg(m))
  if (i < 0) return missing()
  t.splice(i, 1)
  return ok({ ok: true })
})

export const handlers: MockHandler[] = H
