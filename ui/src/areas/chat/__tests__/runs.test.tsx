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
    expect(document.querySelectorAll('.rt[data-list="run-tree"]').length).toBe(1)
    expect(m.text()).toContain('Rewrite the header')
    m.unmount()
  })

  test('test_turn_without_children_has_no_tree', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(lone, [], false) as never })
    expect(document.querySelector('.rt[data-list="run-tree"]')).toBeNull()
    m.unmount()
  })

  test('test_lead_approval_inline', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(lone, [leadAsk], false) as never })
    expect(m.text()).toContain(leadAsk.summary)
    expect(document.querySelector('.rt[data-list="run-tree"]')).toBeNull()
    m.unmount()
  })

  test('test_merge_card_follows_tree', () => {
    const m = mount(<RichTurn turn={turn} text="Done." rich={EMPTY_RICH} live={false} />, { queryData: data(RUNS_SAMPLE.tree, []) as never })
    const tree = document.querySelector('.rt[data-list="run-tree"]') as HTMLElement
    const files = document.querySelector('.rt-mg') as HTMLElement
    expect(tree).not.toBeNull()
    expect(files).not.toBeNull()
    expect(tree.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    m.unmount()
  })
})

describe('a turn with no run', () => {
  test('test_no_run_id_fires_no_run_requests', async () => {
    const calls: string[] = []
    const original = globalThis.fetch
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      calls.push(typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url)
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })
    }) as typeof globalThis.fetch
    const plain: Turn = { ...turn, run_id: undefined }
    const m = mount(<RichTurn turn={plain} text="Done." rich={EMPTY_RICH} live={false} />)
    await new Promise((r) => setTimeout(r, 50))
    expect(calls.filter((c) => c.includes('/api/runs'))).toEqual([])
    m.unmount()
    globalThis.fetch = original
  })
})
