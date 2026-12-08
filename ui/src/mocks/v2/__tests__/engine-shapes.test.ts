import { describe, expect, test } from 'vitest'
import shapes from '../../../api/v2/engine-shapes.json'
import { mockState, resolveMock } from '../handlers'
import { diffShape } from './diff-shape'

// engine-shapes.json is recorded by tests/ui_contracts/test_v2_engine_shapes.py: the memory answers that
// carry rows (the bank list, a bank's memories and counters), which an empty box cannot record.
// The recording names one bank; the mock has its own, so the id is swapped before asking.
const RECORDED_BANK = encodeURIComponent('hal0:agent:hermes')
const MOCK_BANK = encodeURIComponent('hal0:agent:builder')

describe('memory mocks keep the shapes the engine sends', () => {
  test.each(shapes.engine.map((e) => [e.path, e] as const))('test_mock_matches_engine_shape %s', (_p, e) => {
    const reply = resolveMock(e.method, e.path.replace(RECORDED_BANK, MOCK_BANK), undefined, mockState('default'))
    expect(reply, 'the memory area needs a mock for this route').not.toBeNull()
    expect(reply?.status).toBe(200)
    expect(diffShape(e.shape, reply?.body, '$')).toEqual([])
  })
})
