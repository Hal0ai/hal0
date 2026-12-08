import { describe, expect, test } from 'vitest'
import { EMPTY_RICH, parseRunEvent, reduceRich, reduceText } from '../events'
import type { ApprovalRequest, RunEvent } from '../../../api/v2/types'

const approval = (state: ApprovalRequest['state']): ApprovalRequest => ({
  id: 'ap-1',
  run_id: 'run-4f2b',
  root_run_id: 'run-4f2a',
  agent: 'builder',
  summary: 'Write the pricing page',
  tool: 'write_file',
  created_at: '2026-12-08T09:00:00Z',
  state,
})

describe('run events', () => {
  test('test_parse_rejects_unknown_type_and_missing_fields', () => {
    expect(parseRunEvent({ seq: 1, type: 'nope', run_id: 'r' })).toBeNull()
    expect(parseRunEvent({ seq: 1, type: 'text.delta', run_id: 'r' })).toBeNull()
    expect(parseRunEvent({ type: 'text.delta', run_id: 'r', text: 'hi' })).toBeNull()
    expect(parseRunEvent({ seq: 1, type: 'text.delta', text: 'hi' })).toBeNull()
    expect(parseRunEvent('not an event')).toBeNull()
    expect(parseRunEvent(null)).toBeNull()
    expect(parseRunEvent({ seq: 1, type: 'text.delta', run_id: 'r', text: 'hi' })).toEqual({
      seq: 1,
      type: 'text.delta',
      run_id: 'r',
      text: 'hi',
    })
  })

  test('test_malformed_event_is_skipped_and_text_kept', () => {
    const good = parseRunEvent({ seq: 2, type: 'text.delta', run_id: 'r', text: 'kept' })
    expect(good).not.toBeNull()
    expect(parseRunEvent({ seq: 3, type: 'text.delta', run_id: 'r' })).toBeNull()
    expect(reduceText(reduceText('', good as RunEvent), { seq: 3, type: 'text.delta', run_id: 'r', text: '' })).toBe('kept')
  })

  test('test_replayed_events_are_idempotent', () => {
    const delta: RunEvent = { seq: 4, type: 'text.delta', run_id: 'r', text: 'once' }
    const started: RunEvent = { seq: 5, type: 'tool.started', run_id: 'r', tool_id: 't1', name: 'read', summary: 'a file' }
    let rich = reduceRich(EMPTY_RICH, delta)
    rich = reduceRich(rich, started)
    const afterFirst = rich
    const replay = reduceRich(rich, started)
    expect(replay).toBe(afterFirst)
    expect(replay.steps).toHaveLength(1)
    const older = reduceRich(rich, { seq: 1, type: 'text.delta', run_id: 'r', text: 'old' })
    expect(older).toBe(afterFirst)
  })

  test('test_tool_completed_before_started_creates_a_finished_step', () => {
    const done: RunEvent = { seq: 1, type: 'tool.completed', run_id: 'r', tool_id: 't9', duration_ms: 120, ok: true }
    const rich = reduceRich(EMPTY_RICH, done)
    expect(rich.steps).toHaveLength(1)
    expect(rich.steps[0]).toMatchObject({ tool_id: 't9', state: 'ok', duration_ms: 120 })
  })

  test('test_approval_events_keep_one_card_per_approval', () => {
    const asked: RunEvent = { seq: 1, type: 'approval.request', run_id: 'r', approval: approval('pending') }
    const answered: RunEvent = { seq: 2, type: 'approval.decided', run_id: 'r', approval: approval('approved') }
    const rich = reduceRich(reduceRich(EMPTY_RICH, asked), answered)
    expect(rich.approvals).toHaveLength(1)
    expect(rich.approvals[0].state).toBe('approved')
  })

  test('test_text_delta_appends_and_completion_replaces', () => {
    const a: RunEvent = { seq: 1, type: 'text.delta', run_id: 'r', text: 'one ' }
    const b: RunEvent = { seq: 2, type: 'text.delta', run_id: 'r', text: 'two' }
    expect(reduceText(reduceText('', a), b)).toBe('one two')
    const done: RunEvent = { seq: 3, type: 'run.completed', run_id: 'r', output: 'one two three' }
    expect(reduceText(reduceText(reduceText('', a), b), done)).toBe('one two three')
  })

  test('test_unknown_events_change_nothing_but_the_seq', () => {
    const rich = reduceRich(EMPTY_RICH, { seq: 7, type: 'text.delta', run_id: 'r', text: 'x' })
    expect(rich.lastSeq).toBe(7)
    expect(rich.steps).toHaveLength(0)
    expect(rich.approvals).toHaveLength(0)
  })
})
