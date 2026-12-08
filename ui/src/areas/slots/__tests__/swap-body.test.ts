import { describe, expect, test } from 'vitest'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'

// The real swap route reads `model_id` and answers 400 `swap.missing_model` without it
// (`_SlotSwapBody`); the mock now behaves the same, so a wrong key cannot pass here.
describe('swap body', () => {
  test('test_swap_without_model_id_is_refused_like_the_real_route', () => {
    const state = mockState()
    expect(resolveMock('POST', '/api/slots/agent/swap', { model: 'x' }, state)?.status).toBe(400)
    expect(resolveMock('POST', '/api/slots/agent/swap', { model_id: 'x' }, state)?.status).toBe(200)
  })
})
