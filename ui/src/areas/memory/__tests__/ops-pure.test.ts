import { describe, expect, test } from 'vitest'
import {
  banksForFilter,
  bulkText,
  clampOffset,
  filterStatus,
  formatDuration,
  groupErrors,
  liveBankIds,
  mergeOperationLists,
  nextTryText,
  operationStatus,
  operationTarget,
  operationType,
  pageWindow,
  plainError,
  readQueueHealth,
  shortError,
} from '../ops-pure'
import { OPS_COPY } from '../ops-copy'
import { bannedIn } from '../../../ui/__tests__/lint-rules'

describe('plain words', () => {
  test('test_operation_types_read_as_plain_words', () => {
    expect(operationType({ operation_type: 'batch_retain' }).label).toBe('Store a batch')
    expect(operationType({ task_type: 'refresh_mental_model' }).label).toBe('Refresh a mental model')
    expect(operationType({ operation_type: 'weird_new_kind' }).label).toBe('Weird new kind')
    expect(operationType({}).label).toBe('Operation')
  })
  test('test_statuses_map_to_a_word_and_unknown_keeps_its_own', () => {
    expect(operationStatus('pending').word).toBe('waiting')
    expect(operationStatus('processing').word).toBe('running')
    expect(operationStatus('completed').word).toBe('done')
    expect(operationStatus('cancelled').kind).toBe('stopped')
    expect(operationStatus('half_done').word).toBe('half done')
    expect(operationStatus(undefined).word).toBe('not reported')
  })
  test('test_filters_ask_the_engine_for_its_own_status', () => {
    expect(filterStatus('all')).toBeUndefined()
    expect(filterStatus('waiting')).toBe('pending')
    expect(filterStatus('running')).toBe('processing')
    expect(filterStatus('done')).toBe('completed')
  })
  test('test_target_prefers_page_then_file_then_document', () => {
    expect(operationTarget({ mental_model_id: 'mm-1', filename: 'a.md', document_id: 'd' })?.text).toBe('page mm-1')
    expect(operationTarget({ filename: 'a.md' })?.text).toBe('file a.md')
    expect(operationTarget({ document_id: 'doc-7f3a91c2d4' })?.text).toBe('doc …3a91c2d4')
    expect(operationTarget({})).toBeNull()
  })
  test('test_next_try_is_a_duration_or_due', () => {
    const now = Date.parse('2026-12-08T12:00:00Z')
    expect(nextTryText('2026-12-08T12:12:00Z', now)).toBe('next try in 12 min')
    expect(nextTryText('2026-12-08T11:00:00Z', now)).toBe('next try due')
    expect(nextTryText(null, now)).toBeNull()
  })
})

describe('error text', () => {
  test('test_an_error_is_cut_to_one_line_with_the_rest_behind_a_control', () => {
    const e = shortError(`first line\nsecond line`)
    expect(e?.line).toBe('first line')
    expect(e?.more).toBe(true)
    expect(shortError('  ')).toBeNull()
  })
  test('test_groups_that_read_the_same_are_added_together', () => {
    const groups = groupErrors([
      { message: 'boom\nstack a', count: 2 },
      { message: 'boom\nstack b', count: 3 },
      { message: 'other', count: 1 },
    ])
    expect(groups).toEqual([{ message: 'boom', count: 5 }, { message: 'other', count: 1 }])
  })
  test('test_a_body_that_is_not_a_sentence_is_replaced', () => {
    expect(plainError(new Error('{"detail":"x"}'), 'fallback')).toBe('fallback')
    expect(plainError(new Error('Engine busy'))).toBe('Engine busy.')
  })
})

describe('paging and merging', () => {
  test('test_page_window_and_clamp', () => {
    expect(pageWindow(60, 25, 25)).toMatchObject({ page: 2, pages: 3, from: 26, to: 50, hasPrev: true, hasNext: true })
    expect(pageWindow(0, 25, 0)).toMatchObject({ from: 0, to: 0, pages: 1 })
    expect(clampOffset(26, 25, 75)).toBe(25)
  })
  test('test_merge_stops_at_the_oldest_row_every_longer_bank_was_read_to', () => {
    const lists = [
      { bankId: 'a', total: 5, operations: [{ id: '1', created_at: '2026-12-08T12:00:00Z' }, { id: '2', created_at: '2026-12-08T10:00:00Z' }] },
      { bankId: 'b', total: 1, operations: [{ id: '3', created_at: '2026-12-08T09:00:00Z' }] },
    ]
    const merged = mergeOperationLists(lists, { perBank: 2 })
    expect(merged.rows.map((r) => r.id)).toEqual(['1', '2'])
    expect(merged.total).toBe(6)
    expect(merged.capped).toBe(true)
  })
  test('test_all_banks_leaves_out_retired_ones_and_quiet_banks_are_not_asked', () => {
    expect(liveBankIds(['a', 'b'], [{ bank_id: 'a' }, { bank_id: 'b', retired: true }])).toEqual(['a'])
    expect(liveBankIds(['a', 'b'], null)).toEqual(['a', 'b'])
    expect(banksForFilter('failed', ['a', 'b', 'c'], [{ bank_id: 'a', failed: 0 }, { bank_id: 'b', failed: 2 }])).toEqual(['b', 'c'])
    expect(banksForFilter('done', ['a', 'b'], [{ bank_id: 'a', failed: 0 }])).toEqual(['a', 'b'])
  })
})

describe('health answer', () => {
  const ready = (steps: unknown[], extra: Record<string, unknown> = {}) => ({ enabled: true, verdict: 'ok', engine: { reachable: true }, steps, ...extra })
  test('test_cause_is_read_only_while_extraction_is_the_current_step', () => {
    const none = readQueueHealth({ data: ready([{ id: 'extraction', state: 'ok' }]) })
    expect(none).toMatchObject({ kind: 'ready', cause: null })
    const h = readQueueHealth({
      data: ready([{ id: 'extraction', state: 'current', reason_code: 'extraction_recent_failures' }], { extraction: { slot: 'memory', failures_6h: 4, top_errors: [{ message: 'context too long', count: 4 }] } }),
    })
    expect(h.kind === 'ready' && h.cause).toMatchObject({ reason: 'recent_failures', slot: 'memory', failures: 4, window: '6 h', top: { message: 'context too long', count: 4 } })
  })
  test('test_states_off_unsupported_unreachable_failed_loading', () => {
    expect(readQueueHealth({ data: { enabled: false } }).kind).toBe('off')
    expect(readQueueHealth({ data: { verdict: null, reason: 'engine_unsupported' } }).kind).toBe('unsupported')
    expect(readQueueHealth({ data: { verdict: 'unreachable', engine: { reachable: false } } }).kind).toBe('unreachable')
    expect(readQueueHealth({ data: 'x' }).kind).toBe('failed')
    expect(readQueueHealth({ isError: true }).kind).toBe('failed')
    expect(readQueueHealth({}).kind).toBe('loading')
  })
})

describe('bulk text', () => {
  test('test_run_wording', () => {
    expect(bulkText({ phase: 'collecting', action: 'retry' })).toBe('Reading the failed operations.')
    expect(bulkText({ phase: 'running', action: 'discard', done: 0, total: 3 })).toBe('Discarding 1 of 3.')
    expect(bulkText({ phase: 'finished', action: 'retry', done: 2, total: 2, error: null, more: false })).toBe('Queued 2 failed operations again.')
    expect(bulkText({ phase: 'finished', action: 'discard', done: 1, total: 1, error: null, more: false })).toBe('Discarded 1 failed operation.')
    expect(bulkText({ phase: 'finished', action: 'retry', done: 0, total: 0, error: null, more: false })).toBe('Nothing to retry: no failed operation was found.')
    expect(bulkText({ phase: 'finished', action: 'retry', done: 1, total: 3, error: 'Busy.', more: false })).toBe('Stopped after 1 of 3. 2 operations were not retried. Busy.')
  })
  test('test_duration_is_one_unit_rounded_down', () => {
    expect(formatDuration(5 * 3600 + 3540)).toBe('5 h')
    expect(formatDuration(-1)).toBeNull()
  })
})

describe('copy rules', () => {
  const strings = (o: unknown): string[] => (typeof o === 'string' ? [o] : o && typeof o === 'object' ? Object.values(o).flatMap(strings) : [])
  test('test_ops_copy_follows_the_short_text_rules', () => {
    const c = OPS_COPY
    for (const s of [...strings(c.text), ...strings(c.label), ...strings(c.action), ...strings(c.filter), ...strings(c.header)]) {
      expect(s.length, s).toBeLessThanOrEqual(90)
      expect(bannedIn(s), s).toBeNull()
    }
    for (const s of strings(c.tip)) {
      expect(s.length, s).toBeLessThanOrEqual(160)
      expect(bannedIn(s), s).toBeNull()
    }
    for (const s of [...strings(c.label), ...strings(c.action), ...strings(c.header)]) expect(s.split(/\s+/).length, s).toBeLessThanOrEqual(3)
  })
})
