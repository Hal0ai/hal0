// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { BoardView } from '../BoardView'
import { logState } from '../TaskDrawer'
import { assigneeOptions } from '../assignees'
import { stubFetch } from '../../activity/__tests__/helpers'
import { actionsFor, canMove } from '../rules'

const card = (id: string, title: string, status: string) => ({ id, title, status, assignee: 'builder' })
const board = (tasks: ReturnType<typeof card>[]) => ({
  columns: ['triage', 'todo', 'scheduled', 'ready', 'running', 'blocked', 'review', 'done'].map((name) => ({ name, tasks: tasks.filter((t) => t.status === name) })),
  tenants: [],
  assignees: [],
  latest_event_id: 1,
  now: 1,
})
const boards = { boards: [{ slug: 'default', name: 'Default' }], current: 'default' }
const route = { area: 'board' as const, params: {} }
const tick = () => new Promise((r) => setTimeout(r, 20))

let restore: () => void = () => {}
afterEach(() => restore())

describe('board kanban', () => {
  test('test_cards_sit_in_their_columns', async () => {
    restore = stubFetch({ '/api/board/boards': boards, '/api/board/board': board([card('t1', 'Rotate the key', 'ready'), card('t2', 'Write notes', 'triage')]) })
    const m = mount(<BoardView route={route} />)
    await tick()
    expect(m.q('[data-column=ready]').textContent).toContain('Rotate the key')
    expect(m.q('[data-column=triage]').textContent).toContain('Write notes')
    m.unmount()
  })
  test('test_empty_board_says_so', async () => {
    restore = stubFetch({ '/api/board/boards': boards, '/api/board/board': board([]) })
    const m = mount(<BoardView route={route} />)
    await tick()
    expect(m.all('.bd-col')).toHaveLength(8)
    expect(m.q('[data-column=ready] .bd-col-empty').textContent).toBe('No tasks')
    m.unmount()
  })
  test('test_not_installed_is_drawn', async () => {
    const original = globalThis.fetch
    globalThis.fetch = (async () => new Response(JSON.stringify({ error: { code: 'board.not_installed', message: 'x' } }), { status: 503, headers: { 'Content-Type': 'application/json' } })) as typeof fetch
    restore = () => {
      globalThis.fetch = original
    }
    const m = mount(<BoardView route={route} />)
    await tick()
    expect(m.text()).toContain('not installed')
    m.unmount()
  })
  test('test_actions_follow_the_move_rules', () => {
    expect(canMove('ready', 'running')).toBe(false)
    expect(canMove('ready', 'done')).toBe(true)
    expect(actionsFor('blocked').map((a) => a.action)).toEqual(['unblock'])
    expect(actionsFor('done').map((a) => a.action)).toEqual(['reopen'])
  })
})

describe('task drawer', () => {
  test('test_drawer_shows_comments_links_and_log', async () => {
    restore = stubFetch({
      '/api/board/boards': boards,
      '/api/board/board': board([card('t4', 'Index the docs', 'running')]),
      '/api/board/tasks/t4': { task: { id: 't4', title: 'Index the docs', status: 'running', assignee: 'builder' }, comments: [{ id: 1, author: 'builder', body: 'Started on this.' }], links: { parents: ['t2'], children: [] }, runs: [] },
      '/api/board/tasks/t4/log': { exists: true, content: 'indexing 12 files', size_bytes: 17 },
    })
    const m = mount(<BoardView route={{ area: 'board', id: 't4', params: {} }} />)
    await tick()
    await tick()
    const t = document.body.textContent ?? ''
    expect(t).toContain('Started on this.')
    expect(t).toContain('t2')
    expect(t).toContain('indexing 12 files')
    m.unmount()
  })
})

interface Call {
  method: string
  path: string
  body: unknown
}

/** A fetch stub that records writes and answers the board reads. */
function recordingFetch(): { calls: Call[]; restore: () => void } {
  const original = globalThis.fetch
  const calls: Call[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
    const path = raw.split('?')[0]
    const method = (init?.method ?? 'GET').toUpperCase()
    if (method !== 'GET') calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    const reads: Record<string, unknown> = {
      '/api/board/boards': boards,
      '/api/board/board': { ...board([card('t1', 'Rotate the key', 'ready')]), assignees: ['builder', 'ops'] },
      '/api/board/tasks/t1': { task: { id: 't1', title: 'Rotate the key', status: 'ready', assignee: 'builder' }, comments: [], links: {}, runs: [] },
      '/api/board/tasks/t1/log': { exists: false, content: '' },
      '/api/board/workers/active': { workers: [{ run_id: 1, task_id: 't1', task_title: 'Rotate the key', profile: 'builder', started_at: 1 }], count: 1 },
      '/api/board/orchestration': { orchestrator_profile: '', default_assignee: '', auto_decompose: true, auto_promote_children: false },
      '/api/board/profiles': { profiles: [{ name: 'builder' }] },
      '/api/board/config': { default_tenant: '' },
    }
    const body = method === 'GET' ? reads[path] : { ok: true }
    if (body === undefined) return new Response('{}', { status: 404, headers: { 'Content-Type': 'application/json' } })
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }) as typeof fetch
  return {
    calls,
    restore: () => {
      globalThis.fetch = original
    },
  }
}

const typeDelete = async () => {
  const input = document.querySelector('.u-modal input') as HTMLInputElement
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'delete')
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
}
const click = (el: Element | null) => el?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
const byLabel = (label: string) => document.body.querySelector(`[aria-label="${label}"]`)
const buttonText = (text: string) => [...document.body.querySelectorAll('button')].find((b) => b.textContent === text) ?? null

describe('task modals', () => {
  test('test_add_task_posts_the_form', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    click(buttonText('Add task'))
    await tick()
    const title = byLabel('Title') as HTMLInputElement
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    set?.call(title, 'Ship the notes')
    title.dispatchEvent(new Event('input', { bubbles: true }))
    await tick()
    click(buttonText('Create'))
    await tick()
    const post = r.calls.find((c) => c.method === 'POST' && c.path === '/api/board/tasks')
    expect(post?.body).toMatchObject({ title: 'Ship the notes', assignee: null, priority: 0 })
    m.unmount()
  })
  test('test_delete_task_asks_then_deletes', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', id: 't1', params: {} }} />)
    await tick()
    await tick()
    click(buttonText('Delete'))
    await tick()
    await typeDelete()
    click([...document.body.querySelectorAll('button')].filter((b) => b.textContent === 'Delete').pop() ?? null)
    await tick()
    expect(r.calls.some((c) => c.method === 'DELETE' && c.path === '/api/board/tasks/t1')).toBe(true)
    m.unmount()
  })
})

describe('drag between columns', () => {
  const drop = (target: Element | null) => {
    const ev = new Event('drop', { bubbles: true, cancelable: true })
    target?.dispatchEvent(ev)
  }
  const over = (target: Element | null): boolean => {
    const ev = new Event('dragover', { bubbles: true, cancelable: true })
    target?.dispatchEvent(ev)
    return ev.defaultPrevented
  }
  test('test_drop_on_an_allowed_column_patches_the_status', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    const cardEl = document.body.querySelector('[data-column=ready] .bd-card')
    cardEl?.dispatchEvent(new Event('dragstart', { bubbles: true }))
    await tick()
    expect(over(document.body.querySelector('[data-column=running]'))).toBe(false)
    expect(over(document.body.querySelector('[data-column=blocked]'))).toBe(true)
    drop(document.body.querySelector('[data-column=blocked]'))
    await tick()
    const patch = r.calls.find((c) => c.method === 'PATCH')
    expect(patch?.path).toBe('/api/board/tasks/t1')
    expect(patch?.body).toEqual({ status: 'blocked' })
    m.unmount()
  })
})

describe('runs and settings tabs', () => {
  test('test_runs_tab_lists_active_workers', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', tab: 'runs', params: {} }} />)
    await tick()
    await tick()
    expect(m.text()).toContain('Rotate the key')
    m.unmount()
  })
  test('test_settings_tab_puts_a_toggle', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', tab: 'settings', params: {} }} />)
    await tick()
    await tick()
    click(byLabel('Split new tasks'))
    await tick()
    const put = r.calls.find((c) => c.method === 'PUT')
    expect(put?.path).toBe('/api/board/orchestration')
    expect(put?.body).toEqual({ auto_decompose: false })
    m.unmount()
  })
})

describe('round 2', () => {
  test('test_empty_column_says_no_tasks', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    expect(document.body.querySelector('[data-column=triage] .bd-col-empty')?.textContent).toBe('No tasks')
    m.unmount()
  })
  test('test_add_modal_hints_unassigned', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    click(buttonText('Add task'))
    await tick()
    expect(document.body.querySelector('.bd-hint')?.textContent).toContain('no assignee')
    m.unmount()
  })
})

/** A board whose task list changes when a write lands, to prove the page refetches. */
function statefulFetch(status: string): { calls: Call[]; restore: () => void } {
  const original = globalThis.fetch
  const calls: Call[] = []
  let tasks = [card('t1', 'Rotate the key', status)]
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
    const path = raw.split('?')[0]
    const method = (init?.method ?? 'GET').toUpperCase()
    const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } })
    if (method !== 'GET') {
      calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined })
      if (method === 'POST' && path === '/api/board/tasks') tasks = [...tasks, card('t2', 'Second task', 'todo')]
      if (method === 'DELETE') tasks = []
      return json({ ok: true })
    }
    if (path === '/api/board/boards') return json(boards)
    if (path === '/api/board/board') return json({ ...board(tasks), assignees: ['builder'] })
    if (path === '/api/board/tasks/t1') return json({ task: tasks[0] ?? card('t1', 'Rotate the key', status), comments: [], links: {}, runs: [] })
    if (path === '/api/board/tasks/t1/log') return json({ exists: false, content: '' })
    return new Response('{}', { status: 404, headers: { 'Content-Type': 'application/json' } })
  }) as typeof fetch
  return { calls, restore: () => void (globalThis.fetch = original) }
}

describe('round 3', () => {
  test('test_board_refetches_after_add', async () => {
    const r = statefulFetch('ready')
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    expect(m.text()).not.toContain('Second task')
    click(buttonText('Add task'))
    await tick()
    const title = byLabel('Title') as HTMLInputElement
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(title, 'Second task')
    title.dispatchEvent(new Event('input', { bubbles: true }))
    await tick()
    click(buttonText('Create'))
    await tick()
    await tick()
    await tick()
    expect(m.text()).toContain('Second task')
    m.unmount()
  })
  test('test_reassign_always_reclaims_first', async () => {
    const r = statefulFetch('running')
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', id: 't1', params: {} }} />)
    await tick()
    await tick()
    click(buttonText('Reassign'))
    await tick()
    click([...document.body.querySelectorAll('button')].filter((b) => b.textContent === 'Reassign').pop() ?? null)
    await tick()
    const post = r.calls.find((c) => c.path === '/api/board/tasks/t1/reassign')
    expect(post?.body).toMatchObject({ reclaim_first: true })
    m.unmount()
  })
  test('test_delete_of_a_running_task_is_a_plain_delete', async () => {
    const r = statefulFetch('running')
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', id: 't1', params: {} }} />)
    await tick()
    await tick()
    click(buttonText('Delete'))
    await tick()
    expect(document.body.textContent).toContain('The worker stops first.')
    expect(document.body.textContent).toContain('hard delete, not an archive')
    expect(document.body.textContent).toContain('There is no undo')
    await typeDelete()
    click([...document.body.querySelectorAll('button')].filter((b) => b.textContent === 'Delete').pop() ?? null)
    await tick()
    await tick()
    const seq = r.calls.map((c) => `${c.method} ${c.path}`)
    expect(seq).toEqual(['DELETE /api/board/tasks/t1'])
    m.unmount()
  })
  test('test_drawer_shows_description_and_no_output', async () => {
    const r = statefulFetch('ready')
    restore = r.restore
    const m = mount(<BoardView route={{ area: 'board', id: 't1', params: {} }} />)
    await tick()
    await tick()
    const t = document.body.textContent ?? ''
    expect(t).toContain('No description.')
    expect(t).toContain('No worker output yet.')
    expect(buttonText('Edit')).not.toBeNull()
    m.unmount()
  })
})

describe('worker log states', () => {
  test('test_log_state_rules', () => {
    expect(logState(undefined)).toBe('none')
    expect(logState({ exists: false, content: '' })).toBe('none')
    expect(logState({ exists: true, content: 'Session: local-abc123\n' })).toBe('session')
    expect(logState({ exists: true, content: 'Session: local-abc123\nran 3 steps\n' })).toBe('full')
  })
  const drawer = async (content: string, exists = true) => {
    const original = globalThis.fetch
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const path = String(typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url).split('?')[0]
      const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } })
      if (path === '/api/board/boards') return json(boards)
      if (path === '/api/board/board') return json(board([card('t1', 'x', 'running')]))
      if (path === '/api/board/tasks/t1') return json({ task: card('t1', 'x', 'running'), comments: [], links: {}, runs: [] })
      if (path === '/api/board/tasks/t1/log') return json({ exists, content })
      return new Response('{}', { status: 404 })
    }) as typeof fetch
    restore = () => void (globalThis.fetch = original)
    const m = mount(<BoardView route={{ area: 'board', id: 't1', params: {} }} />)
    await tick()
    await tick()
    return m
  }
  test('test_no_log_says_no_output_yet', async () => {
    const m = await drawer('', false)
    expect(document.body.textContent).toContain('No worker output yet.')
    m.unmount()
  })
  test('test_session_line_only_explains_when_output_appears', async () => {
    const m = await drawer('Session: local-abc123\n')
    const t = document.body.textContent ?? ''
    expect(t).toContain('Session: local-abc123')
    expect(t).toContain('Output appears when the worker exits.')
    expect(document.body.querySelector('pre.bd-log')).toBeNull()
    m.unmount()
  })
  test('test_full_log_is_framed', async () => {
    const m = await drawer('Session: local-abc123\nran 3 steps\n')
    expect(document.body.querySelector('pre.bd-log')?.textContent).toContain('ran 3 steps')
    expect(document.body.textContent).not.toContain('Output appears when')
    m.unmount()
  })
})

describe('round 4', () => {
  test('test_drawer_closes_and_stops_polling_when_the_task_is_gone', async () => {
    const original = globalThis.fetch
    const asked: string[] = []
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const path = String(typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url).split('?')[0]
      asked.push(path)
      const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { 'Content-Type': 'application/json' } })
      if (path === '/api/board/boards') return json(boards)
      if (path === '/api/board/board') return json(board([]))
      return json({ error: { code: 'board.upstream_error', message: 'no such task' } }, 404)
    }) as typeof fetch
    restore = () => void (globalThis.fetch = original)
    let closed = 0
    const { TaskDrawer } = await import('../TaskDrawer')
    const m = mount(<TaskDrawer id="gone" onClose={() => (closed += 1)} onOpen={() => {}} onModal={() => {}} />)
    await tick()
    await tick()
    expect(closed).toBeGreaterThan(0)
    const before = asked.filter((p) => p.includes('/tasks/gone')).length
    await tick()
    await tick()
    expect(asked.filter((p) => p.includes('/tasks/gone')).length).toBe(before)
    m.unmount()
  })
})

describe('assignee labels', () => {
  test('test_options_say_what_the_dispatcher_does', () => {
    const o = assigneeOptions(['default', 'builder'])
    expect(o.map((x) => x.label)).toEqual(['Nobody (waits until someone is assigned)', 'default (main Hermes profile, starts at once)', 'builder'])
    expect(o.map((x) => x.value)).toEqual(['', 'default', 'builder'])
  })
  test('test_add_modal_hints_follow_the_choice', async () => {
    const r = recordingFetch()
    restore = r.restore
    const m = mount(<BoardView route={route} />)
    await tick()
    click(buttonText('Add task'))
    await tick()
    expect(document.body.querySelector('.bd-hint')?.textContent).toContain('no assignee')
    m.unmount()
  })
})

describe('round 5', () => {
  test('test_a_deleted_current_board_falls_back_and_stops_polling', async () => {
    const original = globalThis.fetch
    const asked: string[] = []
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const raw = String(typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url)
      asked.push(raw)
      const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } })
      if (raw.startsWith('/api/board/boards')) return json(boards)
      return json(board([]))
    }) as typeof fetch
    restore = () => void (globalThis.fetch = original)
    const m = mount(<BoardView route={{ area: 'board', params: { board: 'gone' } }} />)
    await tick()
    await tick()
    expect(asked.some((u) => u.includes('board=gone'))).toBe(false)
    m.unmount()
  })
})

describe('board filters', () => {
  const tasks = [
    { ...card('t1', 'Rotate the key', 'blocked'), tenant: 'ops' },
    { ...card('t2', 'Write notes', 'ready'), assignee: 'scout', tenant: 'docs' },
    { ...card('t3', 'Old thing', 'ready'), assignee: 'scout' },
  ]
  const setup = async () => {
    restore = stubFetch({ '/api/board/boards': boards, '/api/board/board': board(tasks) })
    const m = mount(<BoardView route={route} />)
    await tick()
    return m
  }
  const type = async (m: ReturnType<typeof mount>, value: string) => {
    const input = m.q('input[aria-label="Filter cards…"]') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  test('test_search_and_clear', async () => {
    const m = await setup()
    await type(m, 'notes')
    expect(m.text()).toContain('Write notes')
    expect(m.text()).not.toContain('Rotate the key')
    await act(async () => { (m.all('button').find((b) => b.textContent === 'Clear') as HTMLElement).click() })
    expect(m.text()).toContain('Rotate the key')
    m.unmount()
  })
  test('test_attention_only_keeps_blocked_and_review', async () => {
    const m = await setup()
    await act(async () => { (m.q('[aria-label="Needs attention only"]') as HTMLElement).click() })
    expect(m.text()).toContain('Rotate the key')
    expect(m.text()).not.toContain('Write notes')
    m.unmount()
  })
  test('test_lanes_by_profile_name_the_assignee', async () => {
    const m = await setup()
    await act(async () => { (m.q('[aria-label="Lanes by profile"]') as HTMLElement).click() })
    expect(m.q('[data-column=ready] .bd-lane-head').textContent).toBe('scout')
    m.unmount()
  })
})
