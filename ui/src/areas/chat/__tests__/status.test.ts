import { describe, expect, test } from 'vitest'
import { STATUS } from '../copy'
import { STALL_AFTER_S, describeStatus, toolLabel, type StatusInput } from '../status'

const base: StatusInput = {
  runState: 'running',
  streamStatus: 'streaming',
  slot: 'agent',
  hasText: false,
  tool: null,
  pendingApprovals: 0,
  sinceSent: 4,
  sinceEvent: 1,
}
const say = (over: Partial<StatusInput>) => describeStatus({ ...base, ...over })

describe('run status line', () => {
  test('test_status_sent_before_the_first_event', () => {
    const s = say({ runState: null, streamStatus: 'idle' })
    expect([s.kind, s.text]).toEqual(['sent', STATUS.sent])
  })
  test('test_status_waiting_for_the_slot_says_slot_and_wait', () => {
    const s = say({ runState: 'queued', sinceSent: 75 })
    expect(s.kind).toBe('waiting')
    expect(s.text).toBe('Waiting for the agent slot. Waited 1m 15s.')
    expect(s.mark).toBe('queued')
  })
  test('test_status_waiting_uses_the_reason_the_box_gives', () => {
    expect(say({ runState: 'queued', queueReason: 'the agent slot has another run', sinceSent: 9 }).text).toBe('Waiting: the agent slot has another run. Waited 9s.')
  })
  test('test_status_swap', () => {
    const s = say({ runState: 'queued-for-swap', slot: 'code', sinceSent: 30 })
    expect([s.kind, s.text]).toEqual(['swapping', 'The code slot is switching its model. Waited 30s.'])
  })
  test('test_status_thinking_has_a_timer', () => {
    expect(say({ sinceSent: 12 }).text).toBe('Thinking for 12s.')
  })
  test('test_status_tool_names_the_tool_and_time', () => {
    const s = say({ tool: { name: 'read_file', seconds: 7 } })
    expect([s.kind, s.text]).toEqual(['tool', 'Running the tool Read file for 7s.'])
  })
  test('test_status_writing', () => {
    expect(say({ hasText: true }).kind).toBe('writing')
  })
  test('test_status_approval', () => {
    expect(say({ runState: 'waiting-approval' }).kind).toBe('approval')
    expect(say({ pendingApprovals: 1 }).kind).toBe('approval')
  })
  test('test_status_finished_stopped_failed_close_the_line', () => {
    const done = say({ runState: 'done', streamStatus: 'done', sinceSent: 65 })
    expect([done.kind, done.text, done.open]).toEqual(['finished', 'Finished in 1m 5s.', false])
    const stopped = say({ runState: 'cancelled', streamStatus: 'done' })
    expect([stopped.kind, stopped.open]).toEqual(['stopped', false])
    const failed = say({ runState: 'failed', streamStatus: 'failed' })
    expect([failed.kind, failed.text, failed.tone]).toEqual(['failed', STATUS.failed, 'err'])
  })
  test('test_status_a_broken_stream_is_a_failure_with_advice', () => {
    expect(say({ runState: 'running', streamStatus: 'failed' }).kind).toBe('failed')
  })
  test('test_status_stalls_after_the_named_constant', () => {
    expect(say({ sinceEvent: STALL_AFTER_S - 1 }).stalled).toBe(false)
    const s = say({ sinceEvent: STALL_AFTER_S })
    expect([s.stalled, s.tone]).toEqual([true, 'warn'])
    expect(s.text).toContain('Nothing new from the agent')
  })
  test('test_status_a_slow_tool_still_names_the_tool_and_offers_stop', () => {
    const s = say({ tool: { name: 'shell', seconds: 90 }, sinceEvent: 90 })
    expect([s.kind, s.stalled]).toEqual(['tool', true])
  })
  test('test_status_is_never_blank', () => {
    for (const runState of [null, 'queued', 'queued-for-swap', 'running', 'waiting-approval', 'done', 'failed', 'cancelled'] as const)
      for (const streamStatus of ['idle', 'streaming', 'done', 'failed'] as const) expect(say({ runState, streamStatus }).text.length).toBeGreaterThan(5)
  })
  test('test_status_tool_id_reads_as_words_with_the_id_kept', () => {
    expect(toolLabel('mcp__hal0_admin__slot_list')).toBe('Slot list')
    expect(toolLabel('read_file')).toBe('Read file')
    expect(toolLabel('mcp__x__')).toBe('mcp__x__')
    const s = say({ tool: { name: 'mcp__hal0_admin__slot_list', seconds: 1 } })
    expect(s.text).toBe('Running the tool Slot list for 1s.')
    expect(s.title).toBe('Tool id: mcp__hal0_admin__slot_list')
  })
  test('test_status_sending_is_the_first_frame', () => {
    const s = say({ runState: null, streamStatus: 'idle', sending: true })
    expect([s.kind, s.text]).toEqual(['sent', 'Sending.'])
  })
})
