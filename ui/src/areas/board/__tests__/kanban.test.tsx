// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { BoardView } from '../BoardView'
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
    expect(m.text()).toContain('No tasks yet')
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
