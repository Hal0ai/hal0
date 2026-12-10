import { describe, expect, test } from 'vitest'
import type { MemoryHealthReport, MemoryHealthStep } from '../../../api/v2/memory'
import {
  KNOWN_REASON_CODES,
  PARTIAL_BANKS_NOTE,
  PARTIAL_EMBEDDER_NOTE,
  TRUNCATED_NOTE,
  buildPath,
  embedderNotice,
  embedderView,
  healthVerdict,
  incompleteNote,
  labelledFigures,
  readableError,
  segmentsText,
  stepCopy,
  switchCommand,
} from '../health'

const clear = (id: string): MemoryHealthStep => ({ id, state: 'clear', waits_on: null, reason_code: null, figures: {} })

function report(over: Partial<MemoryHealthReport> = {}): MemoryHealthReport {
  return {
    enabled: true,
    verdict: 'clear',
    checked_at: '2026-12-10T09:00:00Z',
    partial: [],
    engine: { reachable: true, version: '1.2.0' },
    extraction: { slot: 'memory', mode: 'dedicated', slot_resolves: true, llm_reachable: true, concurrency: 2, failures_6h: 0, top_errors: [] },
    embedder: {
      recorded: { provider: 'local', model: 'hs-embed-1' },
      configured: { provider: 'local', model: 'hs-embed-1' },
      mixed: false,
      needs_switch: false,
      conflict: null,
      informational: false,
    },
    queue: { waiting: 0, failed: 0, oldest_waiting_s: null, consolidation_pending: 0, consolidation_failed: 0, by_bank: [], truncated: false },
    knowledge: { pages: 0, pages_stale: 0, models: 2, models_stale: 0, refresh_failed: 0, last_success_at: null },
    banks: { layout: 'two_bank', total: 2, facts: 10, list: [] },
    writes: null,
    steps: ['engine', 'extraction', 'queue', 'embedder', 'knowledge'].map(clear),
    ...over,
  }
}

const open = (id: string, state: 'current' | 'waiting', code: string, figures: Record<string, unknown> = {}, waits_on: string | null = null): MemoryHealthStep => ({
  id,
  state,
  waits_on,
  reason_code: code,
  figures,
})

const withSteps = (steps: MemoryHealthStep[], over: Partial<MemoryHealthReport> = {}) => report({ verdict: 'attention', steps, ...over })

describe('the repair path', () => {
  test('leaves out the engine step and numbers the rest in the route order', () => {
    const path = buildPath(report())
    expect(path.map((s) => s.id)).toEqual(['extraction', 'queue', 'embedder', 'knowledge'])
    expect(path.map((s) => s.position)).toEqual([1, 2, 3, 4])
    expect(path.every((s) => s.state === 'clear')).toBe(true)
  })

  test('the first open step is current and a later one names what it waits on', () => {
    const r = withSteps([
      clear('engine'),
      open('extraction', 'current', 'extraction_llm_unreachable', { slot_resolves: true }),
      open('queue', 'waiting', 'queue_operations_failed', { failed: 3, waiting: 0 }, 'extraction'),
      clear('embedder'),
      clear('knowledge'),
    ])
    const path = buildPath(r)
    expect(path[0].state).toBe('current')
    expect(path[0].title).toBe('Reconnect extraction to its model')
    expect(segmentsText(path[0].body)).toContain('the memory slot, and its model is not accepting connections')
    expect(path[1].state).toBe('waiting')
    expect(path[1].waitsOn).toBe('Waiting on step 1: storing memories')
    expect(path[1].command).toBeNull()
  })

  test('a verdict names the first step and says how many wait on it', () => {
    const r = withSteps([
      clear('engine'),
      open('extraction', 'current', 'extraction_slot_unresolved'),
      open('queue', 'waiting', 'queue_waiting_too_long', { waiting: 4, oldest_waiting_s: 7200 }, 'extraction'),
      clear('embedder'),
      clear('knowledge'),
    ])
    const v = healthVerdict(r)
    expect(v.kind).toBe('attention')
    expect(v.lead).toBe('2 things need you')
    expect(v.detail).toBe('Start with step 1, storing memories: give the extraction slot a model. The other one waits on it, in the order below.')
  })

  test('a clear box says what was checked', () => {
    const v = healthVerdict(report())
    expect(v.lead).toBe('Nothing needs attention')
    expect(v.chip).toEqual({ tone: 'ok', word: 'working' })
    expect(v.qualifier).toBeNull()
  })
})

describe('the words of each step', () => {
  const stepFor = (code: string, figures: Record<string, unknown> = {}, r: MemoryHealthReport | null = report()) =>
    stepCopy({ id: 'x', reason_code: code, figures }, r)

  test.each([
    ['engine_unreachable', 'Check the memory engine service'],
    ['extraction_slot_unresolved', 'Give the extraction slot a model'],
    ['extraction_llm_unreachable', 'Reconnect extraction to its model'],
    ['extraction_recent_failures', 'Fix what is failing when memories are stored'],
    ['queue_operations_failed', 'Retry or discard the failed operations'],
    ['queue_waiting_too_long', 'Find out why the queue is not moving'],
    ['embedder_record_unreadable', 'Repair the embedder record'],
    ['embedder_store_unavailable', 'Bring the memory store back'],
    ['embedder_conflict', 'Make the embedder record and the engine agree'],
    ['embedder_mixed', 'Re-embed the store on one embedder'],
    ['embedder_needs_switch', 'Re-embed the store on the embedder settings ask for'],
    ['knowledge_refresh_failed', 'Refresh the knowledge that failed'],
    ['knowledge_stale', 'Refresh stale knowledge'],
  ])('%s is titled "%s"', (code, title) => {
    const copy = stepFor(code)
    expect(copy.known).toBe(true)
    expect(copy.title).toBe(title)
  })

  test('every known code is covered above', () => {
    expect(KNOWN_REASON_CODES).toHaveLength(13)
  })

  test('recent failures count the attempts over the window', () => {
    const copy = stepFor('extraction_recent_failures', { failures: 4, window_s: 21600 })
    expect(segmentsText(copy.body)).toContain('4 attempts to store a memory failed in the last 6 h.')
  })

  test('the queue that is not moving says how long it has waited and the limit', () => {
    const copy = stepFor('queue_waiting_too_long', { waiting: 3, oldest_waiting_s: 7200, max_waiting_age_s: 1800 })
    expect(segmentsText(copy.body)).toBe('3 operations are waiting, the oldest for 2 h. Nothing has failed, but this page asks for you once one has waited longer than 30 min.')
  })

  test('the embedder conflict names both embedders', () => {
    const r = report({
      embedder: {
        recorded: { provider: 'local', model: 'hs-embed-1' },
        configured: { provider: 'local', model: 'hs-embed-1' },
        mixed: false,
        needs_switch: false,
        conflict: { live: { provider: 'local', model: 'bge-small' }, on_disk: { provider: 'local', model: 'bge-small' } },
        informational: false,
      },
    })
    const copy = stepFor('embedder_conflict', {}, r)
    expect(segmentsText(copy.body)).toContain('the running engine is on bge-small and its unit files would start it on bge-small')
  })

  test('a code the page has no words for still gets a row with plain figures', () => {
    const copy = stepCopy({ id: 'queue', reason_code: 'something_new', figures: { waiting: 1200, oldest_waiting_s: 90, slot_resolves: false, top_errors: [{ message: 'x', count: 1 }], note: 'two\nlines' } }, report())
    expect(copy.known).toBe(false)
    expect(copy.title).toBe('The queue needs attention')
    expect(labelledFigures({ waiting: 1200, oldest_waiting_s: 90, slot_resolves: false, top_errors: [1], note: 'two\nlines' })).toEqual([
      { label: 'Waiting operations', value: '1,200' },
      { label: 'Oldest waiting', value: '1 min' },
      { label: 'The extraction slot has a model', value: 'no' },
      { label: 'Note', value: 'two' },
    ])
  })

  test('engine error placeholders read as words', () => {
    expect(readableError('exceeded the <n>s limit from <host> for <id>')).toBe('exceeded the Ns limit from a host for ID')
  })
})

describe('the embedder', () => {
  const emb = (over: Record<string, unknown>) =>
    ({
      recorded: { provider: 'local', model: 'hs-embed-1' },
      configured: { provider: 'local', model: 'bge-small' },
      mixed: false,
      needs_switch: false,
      conflict: null,
      informational: false,
      ...over,
    }) as unknown as MemoryHealthReport['embedder']

  test('tells the states apart', () => {
    expect(embedderView(null).state).toBe('unknown')
    expect(embedderView(emb({ configured: { provider: 'local', model: 'hs-embed-1' } })).state).toBe('clean')
    expect(embedderView(emb({ needs_switch: true })).state).toBe('differs')
    expect(embedderView(emb({ mixed: true })).state).toBe('mixed')
    expect(embedderView(emb({ informational: true })).state).toBe('informational')
    expect(embedderView(emb({ conflict: { live: { provider: 'local', model: 'x' } } })).state).toBe('conflict')
  })

  test('the quiet notice is for the informational case only', () => {
    expect(embedderNotice(embedderView(emb({ needs_switch: true })))).toBeNull()
    const note = embedderNotice(embedderView(emb({ informational: true })))
    expect(segmentsText(note ?? [])).toBe('This store was built with hs-embed-1 and the engine stays on it. Settings ask for bge-small, which has no effect until the store is re-embedded.')
  })

  test('the switch command is a dry run, towards the configured model', () => {
    expect(switchCommand(emb({}))).toBe('hal0 memory embedder switch bge-small')
    expect(switchCommand(emb({ configured: { provider: 'litellm', model: 'e5' } }))).toBe('hal0 memory embedder switch e5 --provider litellm')
    expect(switchCommand(emb({ configured: { provider: 'local', model: 'two words' }, recorded: { provider: 'local', model: 'a b' } }))).toBeNull()
    expect(switchCommand(emb({}))).not.toContain('--apply')
  })

  test('the command is offered on the current embedder step only', () => {
    const steps = [clear('engine'), clear('extraction'), clear('queue'), open('embedder', 'current', 'embedder_needs_switch'), open('knowledge', 'waiting', 'knowledge_stale', {}, 'embedder')]
    const path = buildPath(withSteps(steps, { embedder: emb({ needs_switch: true }) }))
    const cmd = path.find((s) => s.id === 'embedder')?.command
    expect(cmd?.command).toBe('hal0 memory embedder switch bge-small')
    expect(cmd?.note).toContain('dry run by default')
    expect(path.find((s) => s.id === 'knowledge')?.command).toBeNull()
  })

  test('a record that cannot be read points at the doctor, not at a switch', () => {
    const steps = [clear('engine'), clear('extraction'), clear('queue'), open('embedder', 'current', 'embedder_record_unreadable'), clear('knowledge')]
    const path = buildPath(withSteps(steps, { embedder: emb({}) }))
    expect(path.find((s) => s.id === 'embedder')?.command?.command).toBe('hal0 doctor')
  })
})

describe('what was cut short', () => {
  test('says so for each gap and never calls the answer plainly clear', () => {
    expect(incompleteNote(report())).toBeNull()
    expect(incompleteNote(report({ partial: ['queue'] }))).toBe(PARTIAL_BANKS_NOTE)
    expect(incompleteNote(report({ partial: ['embedder'] }))).toBe(PARTIAL_EMBEDDER_NOTE)
    const cut = report({ partial: ['banks', 'embedder'], queue: { waiting: 0, failed: 0, oldest_waiting_s: null, consolidation_pending: 0, consolidation_failed: 0, by_bank: [], truncated: true } })
    expect(incompleteNote(cut)).toBe(`${PARTIAL_BANKS_NOTE} ${PARTIAL_EMBEDDER_NOTE} ${TRUNCATED_NOTE}`)
    const v = healthVerdict(cut)
    expect(v.lead).toBe('Nothing needs attention in what was read')
    expect(v.chip).toBeNull()
  })

  test('puts the gap beside the step it touches', () => {
    const path = buildPath(report({ partial: ['queue', 'embedder'] }))
    expect(path.find((s) => s.id === 'queue')?.note).toBe(PARTIAL_BANKS_NOTE)
    expect(path.find((s) => s.id === 'embedder')?.note).toBe(PARTIAL_EMBEDDER_NOTE)
    expect(path.find((s) => s.id === 'extraction')?.note).toBeNull()
  })
})
