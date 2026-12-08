// @vitest-environment happy-dom
// The six delegation and merging states of the prototype each reach the thread from a fixture.
import { describe, expect, test } from 'vitest'
import { runApprovalsKey, runTreeKey } from '../../../api/v2/runs'
import { runMergeKey } from '../../../api/v2/projects'
import type { Turn } from '../../../api/v2/chat'
import { DELEGATION, type DelegationState } from '../../../mocks/v2/runs'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mount } from '../../../test/mount'
import { RichTurn } from '../RichTurn'
import { EMPTY_RICH } from '../stream'

const turn: Turn = { id: 't1', role: 'agent', text: 'Done.', agent: 'hal0', slot: 'agent', model: 'qwen', run_id: 'run-4f2a' }

const show = (state: DelegationState, mode: 'manual' | 'smart' = 'smart') => {
  const s = DELEGATION[state]
  const projects = [{ slug: 'website', name: 'website', path: '/w', default_agent: '', instructions: '', merge_mode: mode, judge_slot: '', protected_paths: [], test_command: '', network_lockdown: false }]
  return mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, {
    queryData: [
      [runTreeKey('run-4f2a'), s.tree],
      [runApprovalsKey('run-4f2a'), s.approvals],
      [runMergeKey('run-4f2a'), s.merge],
      [['chat', 'projects'], projects],
    ] as never,
  })
}
const tips = () => [...document.querySelectorAll('[data-tip]')].map((e) => e.getAttribute('data-tip') ?? '')

describe('delegation states', () => {
  test('test_ic_live_shows_running_children_and_no_merge', () => {
    const m = show('ic-live')
    expect(document.querySelectorAll('.u-list[data-list="run-tree"]').length).toBe(1)
    expect(m.text()).toContain('Rewrite the header')
    expect(document.querySelector('.runs-merge, .runs-merge-line')).toBeNull()
    m.unmount()
  })

  test('test_ic_ask_shows_the_childs_question', () => {
    const m = show('ic-ask')
    expect(m.text()).toContain('Write deploy/site.conf')
    m.unmount()
  })

  test('test_ic_swap_says_the_child_waits_and_why', () => {
    const m = show('ic-swap')
    expect(tips().some((t) => t.includes('the code slot is changing its model'))).toBe(true)
    m.unmount()
  })

  test('test_ic_manual_waits_for_the_operator_with_a_merge_card', () => {
    const m = show('ic-manual', 'manual')
    expect(m.text()).toContain('This project merges by hand.')
    expect([...document.querySelectorAll('button')].map((b) => b.textContent)).toContain('Merge')
    m.unmount()
  })

  test('test_ic_smart_is_one_quiet_line_with_undo', () => {
    const m = show('ic-smart')
    const line = document.querySelector('.runs-merge-line[data-mode="smart"]') as HTMLElement
    expect(line.textContent).toContain('Merged into')
    expect(line.textContent).toContain('Undo')
    expect(document.querySelector('.u-list[data-list="merge-files"]')).toBeNull()
    m.unmount()
  })

  test('test_ic_escalated_asks_even_in_smart_mode', () => {
    const m = show('ic-escalated', 'smart')
    expect(m.text()).toContain('Protected path changed')
    expect(document.querySelector('.u-list[data-list="merge-files"]')).not.toBeNull()
    m.unmount()
  })

  test('test_every_state_is_a_mock_variant_with_its_own_answers', () => {
    for (const v of Object.keys(DELEGATION) as DelegationState[]) {
      const s = mockState(v)
      const tree = resolveMock('GET', '/api/runs/run-4f2a/tree', null, s)
      expect(tree?.status).toBe(200)
      const merge = resolveMock('GET', '/api/projects/website/runs/run-4f2a/merge-request', null, s)
      expect(merge?.status).toBe(DELEGATION[v].merge ? 200 : 404)
    }
    expect(mockState('ic-manual').projects[0].merge_mode).toBe('manual')
  })
})
