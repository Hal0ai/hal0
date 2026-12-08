// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { unwrapRoute } from '../../../api/v2'

describe('the live run routes', () => {
  test('test_run_approvals_answer_inside_an_object', () => {
    expect(unwrapRoute('/api/runs/abc123/approvals', { approvals: [] })).toEqual([])
    expect(() => unwrapRoute('/api/runs/abc123/approvals', [])).toThrow()
  })
})
