import { describe, expect, test } from 'vitest'
import { fmtAdded, isMoe, isMtp, matchesFilter, NO_FILTER, parseParamCount, runsOn, sortModels } from '../modelList'
import { modelRows } from '../rows'

const GB = 1024 ** 3
const rows = modelRows([
  { id: 'dense-8b', name: 'Dense 8B', size_bytes: 8 * GB, capabilities: ['chat'], type: 'llm', runs_on: ['gpu-rocm', 'gpu-vulkan', 'cpu'] },
  { id: 'moe-a3b', name: 'Moe A3B', size_bytes: 20 * GB, capabilities: ['chat'], type: 'llm', tags: ['a3b'], runs_on: ['gpu-vulkan'] },
  { id: 'mtp-27b', name: 'Mtp 27B', size_bytes: 16 * GB, capabilities: ['chat', 'vision'], type: 'llm', tags: ['mtp'], mtp: false, draft: '/models/d.gguf' },
  { id: 'embed-1', name: 'Embed One', size_bytes: GB, capabilities: ['embed'], type: 'embedding', runs_on: ['cpu', 'npu'] },
  { id: 'no-size', name: 'Aardvark', capabilities: ['tts'], type: 'tts' },
])
const by = (id: string) => rows.find((r) => r.id === id)!
const ids = (list: typeof rows) => list.map((r) => r.id)

describe('kind rules mirror the backend', () => {
  test('an explicit mtp fact beats the tag in both directions', () => {
    expect(isMtp(by('mtp-27b'))).toBe(false)
    expect(isMtp(modelRows([{ id: 'x', name: 'x', mtp: true }])[0])).toBe(true)
    expect(isMtp(modelRows([{ id: 'y', name: 'y', tags: ['MTP'] }])[0])).toBe(true)
  })
  test('moe reads the architecture first, then the tags and the id', () => {
    expect(isMoe(by('moe-a3b'))).toBe(true)
    expect(isMoe(modelRows([{ id: 'a', name: 'a', architecture: 'llama', tags: ['moe'] }])[0])).toBe(false)
    expect(isMoe(modelRows([{ id: 'a', name: 'a', architecture: 'mixtral' }])[0])).toBe(true)
    expect(isMoe(by('dense-8b'))).toBe(false)
  })
})

describe('chips', () => {
  test('nothing picked shows every model', () => {
    expect(rows.filter((m) => matchesFilter(m, NO_FILTER))).toHaveLength(rows.length)
  })
  test('chips in one group are OR', () => {
    const f = { ...NO_FILTER, kind: ['moe' as const, 'embed' as const] }
    expect(ids(rows.filter((m) => matchesFilter(m, f)))).toEqual(['moe-a3b', 'mtp-27b', 'embed-1'])  // the mtp tag reads as MOE, as in 1.9
  })
  test('dense means neither mtp nor moe', () => {
    const f = { ...NO_FILTER, kind: ['dense' as const] }
    expect(ids(rows.filter((m) => matchesFilter(m, f)))).toEqual(['dense-8b', 'embed-1', 'no-size'])
  })
  test('drafter, vision and voice read the paired file, the capability and the type', () => {
    expect(ids(rows.filter((m) => matchesFilter(m, { ...NO_FILTER, kind: ['drafter'] })))).toEqual(['mtp-27b'])
    expect(ids(rows.filter((m) => matchesFilter(m, { ...NO_FILTER, kind: ['vision'] })))).toEqual(['mtp-27b'])
    expect(ids(rows.filter((m) => matchesFilter(m, { ...NO_FILTER, kind: ['voice'] })))).toEqual(['no-size'])
  })
  test('groups are AND, and every gpu lane reads as the GPU', () => {
    expect(runsOn(by('dense-8b'))).toEqual(['gpu', 'cpu'])
    const f = { kind: ['dense' as const], runsOn: ['npu' as const], state: [] }
    expect(ids(rows.filter((m) => matchesFilter(m, f)))).toEqual(['embed-1'])
  })
  test('the in-use chip reads the slots bound to the model', () => {
    const held = { ...by('dense-8b'), slots: ['agent'] }
    expect(matchesFilter(held, { ...NO_FILTER, state: ['inuse'] })).toBe(true)
    expect(matchesFilter(by('dense-8b'), { ...NO_FILTER, state: ['inuse'] })).toBe(false)
  })
})

describe('sort', () => {
  test('by name and size, either way', () => {
    expect(ids(sortModels(rows, 'name', 'asc'))).toEqual(['no-size', 'dense-8b', 'embed-1', 'moe-a3b', 'mtp-27b'])
    expect(ids(sortModels(rows, 'size', 'desc'))).toEqual(['moe-a3b', 'mtp-27b', 'dense-8b', 'embed-1', 'no-size'])
  })
  test('a row with no value sinks to the end whatever the direction', () => {
    expect(ids(sortModels(rows, 'size', 'asc')).at(-1)).toBe('no-size')
    expect(ids(sortModels(rows, 'size', 'desc')).at(-1)).toBe('no-size')
  })
  test('the input is left alone', () => {
    const before = ids(rows)
    sortModels(rows, 'size', 'desc')
    expect(ids(rows)).toEqual(before)
  })
})

describe('sort by params and added', () => {
  const list = modelRows([
    { id: 'a', name: 'A', created: 300, params: '27B' },
    { id: 'b', name: 'B', created: 100, params: '350M' },
    { id: 'c', name: 'C', created: 200, params: 1.5e9 },
    { id: 'd', name: 'D' },
  ])
  test('added sorts by the stored time, unknown last either way', () => {
    expect(ids(sortModels(list, 'added', 'desc'))).toEqual(['a', 'c', 'b', 'd'])
    expect(ids(sortModels(list, 'added', 'asc'))).toEqual(['b', 'c', 'a', 'd'])
  })
  test('params sorts by the count, unknown last either way', () => {
    expect(ids(sortModels(list, 'params', 'desc'))).toEqual(['a', 'c', 'b', 'd'])
    expect(ids(sortModels(list, 'params', 'asc'))).toEqual(['b', 'c', 'a', 'd'])
  })
  test('the parser reads K, M, B and T and refuses the rest', () => {
    expect(parseParamCount('74K')).toBe(74e3)
    expect(parseParamCount('1.5B')).toBe(1.5e9)
    expect(parseParamCount('27')).toBe(27e9)
    expect(parseParamCount('big')).toBeNull()
  })
  test('the label is relative for a month, then month and year', () => {
    const now = 1_800_000_000
    expect(fmtAdded(now - 100, now)).toBe('today')
    expect(fmtAdded(now - 3 * 86400, now)).toBe('3d ago')
    expect(fmtAdded(now - 90 * 86400, now)).toMatch(/^[A-Z][a-z]{2} \d{4}$/)
    expect(fmtAdded(null, now)).toBe('–')
  })
})
