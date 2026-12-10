// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import type { ApprovalRequest } from '../../../api/v2/types'
import { ApprovalCard } from '../ApprovalCard'
import { approvalArgParts, runsAsLabel } from '../ApprovalArgs'

const ask = (over: Partial<ApprovalRequest> = {}): ApprovalRequest => ({
  id: 'ap-1', run_id: 'run-1', root_run_id: 'run-1', agent: 'builder', summary: 'Write a file', tool: 'terminal',
  created_at: '2026-12-09T10:00:00Z', state: 'pending', ...over,
})

describe('approval arguments', () => {
  test('test_target_args_come_first_and_whole', () => {
    const body = 'x'.repeat(500)
    const parts = approvalArgParts({ body, path: '/srv/a/b.conf' }, ['path', 'missing'])
    expect(parts.targets).toEqual([['path', '"/srv/a/b.conf"']])
    expect(parts.rest).toEqual([['body', JSON.stringify(body)]])
    expect(parts.full).toContain(body)
  })

  test('test_card_shows_args_and_full_block_in_both_variants', () => {
    for (const variant of ['table', 'chat'] as const) {
      const m = mount(<ApprovalCard approval={ask({ args: { command: 'rm -rf build' }, target_args: ['command'] })} agentKind="hermes-profile" onDecide={async () => {}} variant={variant} />)
      expect(m.q('.apx-target').textContent).toContain('rm -rf build')
      expect(m.text()).toContain('full arguments')
      m.unmount()
    }
  })

  test('test_empty_arguments_say_so', () => {
    const m = mount(<ApprovalCard approval={ask({ args: {} })} agentKind="hermes-profile" onDecide={async () => {}} />)
    expect(m.text()).toContain('no arguments')
    m.unmount()
  })

  test('test_runs_as_lines', () => {
    expect(runsAsLabel({ tool: 'memory_add', runs_as: { identity: 'alice', private: false } })).toBe('Runs as alice')
    expect(runsAsLabel({ tool: 'memory_add', runs_as: { identity: 'alice', private: true } })).toBe('Runs as alice, private mode')
    expect(runsAsLabel({ tool: 'memory_add', runs_as: null })).toBe('Runs as: unknown (queued by an older build)')
    expect(runsAsLabel({ tool: 'terminal', runs_as: null })).toBeNull()
  })
})
