// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { runApprovalsKey, runTreeKey } from '../../../api/v2/runs'
import { runMergeKey } from '../../../api/v2/projects'
import type { Turn } from '../../../api/v2/chat'
import type { ApprovalRequest, RunTreeNode } from '../../../api/v2/types'
import { RUNS_SAMPLE } from '../../../mocks/v2/runs'
import { mount } from '../../../test/mount'
import { RichTurn } from '../RichTurn'
import { EMPTY_RICH } from '../stream'

const turn: Turn = { id: 't1', role: 'agent', text: 'Done.', agent: 'hal0', slot: 'agent', model: 'qwen', run_id: 'run-4f2a' }
const lone: RunTreeNode = { ...RUNS_SAMPLE.tree, children: [] }
const leadAsk: ApprovalRequest = { ...RUNS_SAMPLE.approvals[0], run_id: 'run-4f2a', agent: 'hal0' }

const data = (tree: RunTreeNode, approvals: ApprovalRequest[], merge = true): [readonly unknown[], unknown][] => [
  [runTreeKey('run-4f2a'), tree],
  [runApprovalsKey('run-4f2a'), approvals],
  ...(merge ? ([[runMergeKey('run-4f2a'), RUNS_SAMPLE.merge]] as [readonly unknown[], unknown][]) : []),
]

describe('runs in a turn', () => {
  test('test_turn_with_children_renders_tree', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(RUNS_SAMPLE.tree, [], false) as never })
    expect(document.querySelectorAll('.u-list[data-list="run-tree"]').length).toBe(1)
    expect(m.text()).toContain('Rewrite the header')
    m.unmount()
  })

  test('test_turn_without_children_has_no_tree', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(lone, [], false) as never })
    expect(document.querySelector('.u-list[data-list="run-tree"]')).toBeNull()
    m.unmount()
  })

  test('test_lead_approval_inline', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(lone, [leadAsk], false) as never })
    expect(m.text()).toContain(leadAsk.summary)
    expect(document.querySelector('.u-list[data-list="run-tree"]')).toBeNull()
    m.unmount()
  })

  test('test_merge_card_follows_tree', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(RUNS_SAMPLE.tree, []) as never })
    const tree = document.querySelector('.u-list[data-list="run-tree"]') as HTMLElement
    const files = document.querySelector('.u-list[data-list="merge-files"]') as HTMLElement
    expect(tree).not.toBeNull()
    expect(files).not.toBeNull()
    expect(tree.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    m.unmount()
  })
})
