import { describe, expect, test } from 'vitest'
import type { ActivityRecord } from '../../../api/hooks/useActivity'
import { eventLine, matchesSearch } from '../events'

const rec = (over: Partial<ActivityRecord>): ActivityRecord => ({
  id: 1, ts: '2026-12-09T10:00:00Z', kind: 'action', category: 'board', action: 'board.task.update', target: 't_42', actor: 'mcp:builder',
  severity: 'info', outcome: 'ok', message: 'Updated a task', before: null, after: null, error: null, duration_ms: null, request_id: null, ...over,
})

describe('event line', () => {
  test('test_a_board_event_names_who_and_the_task', () => {
    expect(eventLine(rec({ after: { task: { id: 't_42', title: 'Wire the plugin' } } }))).toBe('Updated a task: Wire the plugin (builder)')
  })
  test('test_a_board_event_without_a_title_falls_back_to_the_id', () => {
    expect(eventLine(rec({}))).toBe('Updated a task: t_42 (builder)')
  })
  test('test_the_dashboard_is_you', () => {
    expect(eventLine(rec({ actor: 'dashboard', target: null }))).toBe('Updated a task (you)')
  })
  test('test_other_events_keep_their_message', () => {
    expect(eventLine(rec({ category: 'slot', message: 'Slot fast came off the NPU' }))).toBe('Slot fast came off the NPU')
  })
})

describe('search', () => {
  const board = rec({ category: 'board', action: 'board.task.create', message: 'Task created', target: 't1' })
  const slot = rec({ id: 2, category: 'slot', action: 'slot.state', message: 'chat is ready', target: 'chat' })
  test('test_event_type_narrows_the_list_to_board_events', () => {
    const rows = [board, slot].filter((r) => matchesSearch(r, 'board.task'))
    expect(rows).toEqual([board])
  })
  test('test_text_and_blank_search_still_match', () => {
    expect(matchesSearch(slot, 'READY')).toBe(true)
    expect(matchesSearch(slot, '')).toBe(true)
    expect(matchesSearch(slot, 'board.task')).toBe(false)
  })
})
