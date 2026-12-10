// @vitest-environment happy-dom
import { act, useState } from 'react'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { RunTree, type RunTreeProps } from '../RunTree'
import type { Agent, ApprovalRequest, Run, RunTreeNode, Step } from '../../../api/v2/types'

const run = (over: Partial<Run> = {}): Run => ({
  id: 'run-4f2a',
  parent_id: null,
  root_id: 'run-4f2a',
  agent: 'hal0',
  install_id: null,
  project: 'website',
  slot: 'agent',
  task: 'Tidy the landing page',
  writes: false,
  state: 'running',
  started_at: '2026-12-08T09:00:00Z',
  ended_at: null,
  rich: true,
  ...over,
})

const root = (children: Run[] = [], over: Partial<RunTreeNode> = {}): RunTreeNode => ({ ...run(over), children })

const child = (id: string, over: Partial<Run> = {}): Run =>
  run({ id, parent_id: 'run-4f2a', root_id: 'run-4f2a', agent: 'builder', slot: 'code', task: 'Rewrite the header', writes: true, started_at: '2026-12-08T09:01:00Z', ...over })

const step = (over: Partial<Step> = {}): Step => ({
  tool_id: 'tool-1',
  name: 'read_file',
  summary: 'read the header',
  state: 'ok',
  duration_ms: 120,
  ...over,
})

const approval = (over: Partial<ApprovalRequest> = {}): ApprovalRequest => ({
  id: 'ap-1',
  run_id: 'run-4f2b',
  root_run_id: 'run-4f2a',
  agent: 'builder',
  summary: 'Write the pricing page',
  tool: 'write_file',
  created_at: '2026-12-08T09:02:00Z',
  state: 'pending',
  ...over,
})

const agents: Agent[] = [
  { name: 'hal0', kind: 'hermes-profile', created_at: '2026-12-08T08:00:00Z', grants: { slots: [], default_slot: 'agent', shared: 'read', private_read: false, private_write: false, tools: [], may_run: [] } },
  { name: 'builder', kind: 'hermes-profile', created_at: '2026-12-08T08:00:00Z', grants: { slots: [], default_slot: 'code', shared: 'read', private_read: false, private_write: false, tools: [], may_run: [] } },
  { name: 'claude-code', kind: 'claude-code', created_at: '2026-12-08T08:00:00Z', grants: { slots: [], default_slot: 'code', shared: 'read', private_read: false, private_write: false, tools: [], may_run: [] } },
]

function Harness({ initialOpen = {}, ...rest }: Omit<RunTreeProps, 'open' | 'onToggle'> & { initialOpen?: Record<string, boolean> }) {
  const [open, setOpen] = useState<Record<string, boolean>>(initialOpen)
  return <RunTree {...rest} open={open} onToggle={(id) => setOpen((o) => ({ ...o, [id]: !o[id] }))} />
}

const base = (over: Partial<RunTreeProps> = {}): Omit<RunTreeProps, 'open' | 'onToggle'> => ({
  root: root(),
  steps: {},
  approvals: [],
  onDecide: async () => {},
  ...over,
})

const rows = (m: ReturnType<typeof mount>) =>
  m.all('.u-list-row[data-list=run-tree]').filter((r) => !r.classList.contains('u-list-head'))

/** Click the nth match of a selector. */
async function clickIndex(m: ReturnType<typeof mount>, selector: string, index: number) {
  const el = m.all(selector)[index]
  if (!el) throw new Error(`no element matches "${selector}" at ${index}`)
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

describe('RunTree', () => {
  test('test_an_empty_approval_queue_says_so', () => {
    const m = mount(<RunTree {...base()} open={{}} onToggle={() => {}} />)
    expect(m.all('[data-testid=approvals-empty]')).toHaveLength(1)
    m.unmount()
  })

  test('test_lead_then_children_in_start_order', () => {
    const m = mount(
      <RunTree
        {...base({
          root: root([
            child('run-4f2c', { agent: 'scout', started_at: '2026-12-08T09:03:00Z' }),
            child('run-4f2b', { started_at: '2026-12-08T09:01:00Z' }),
          ]),
        })}
        open={{}}
        onToggle={() => {}}
      />,
    )
    const tasks = rows(m).map((r) => r.querySelector('[data-col=task]')?.textContent)
    expect(tasks).toEqual(['Tidy the landing page', 'Rewrite the header', 'Rewrite the header'])
    expect(rows(m)[0].querySelector('[data-col=agent]')?.textContent).toBe('H')
    expect(rows(m)[1].querySelector('[data-col=agent]')?.textContent).toBe('B')
    m.unmount()
  })

  test('test_each_state_maps_to_one_mark_tone_and_no_state_word_is_visible', () => {
    const cases: { state: Run['state']; tone: string; word: string }[] = [
      { state: 'queued', tone: 'idle', word: 'queued' },
      { state: 'queued-for-swap', tone: 'warn', word: 'queued' },
      { state: 'running', tone: 'live', word: 'running' },
      { state: 'waiting-approval', tone: 'live', word: 'waiting' },
      { state: 'done', tone: 'ok', word: 'done' },
      { state: 'failed', tone: 'err', word: 'failed' },
      { state: 'cancelled', tone: 'idle', word: 'cancelled' },
    ]
    for (const c of cases) {
      const m = mount(
        <RunTree {...base({ root: root([], { state: c.state }) })} open={{}} onToggle={() => {}} />,
      )
      const mark = m.q('[data-col=state] .u-mark')
      expect(mark.className, c.state).toContain(`u-mark-${c.tone}`)
      expect(mark.getAttribute('data-tip')?.toLowerCase(), c.state).toContain(c.word)
      expect(m.text().toLowerCase(), c.state).not.toMatch(new RegExp(`\\b${c.word}\\b`))
      m.unmount()
    }
  })

  test('test_queued_for_swap_tip_carries_reason', () => {
    const m = mount(
      <RunTree
        {...base({ root: root([], { state: 'queued-for-swap', queue_reason: 'the code slot is swapping its model' }) })}
        open={{}}
        onToggle={() => {}}
      />,
    )
    expect(m.q('[data-col=state] .u-mark').getAttribute('data-tip')).toContain('the code slot is swapping its model')
    m.unmount()
  })

  test('test_child_steps_expand_and_collapse', async () => {
    const m = mount(
      <Harness
        {...base({ root: root([child('run-4f2b')]), steps: { 'run-4f2b': [step()] } })}
        initialOpen={{}}
      />,
    )
    expect(m.text()).not.toContain('read the header')
    await clickIndex(m, '[aria-label="Show details"]', 1)
    expect(m.text()).toContain('read the header')
    expect(m.q('.runs-step .u-mark').getAttribute('data-tip')).toBe('Done')
    await clickIndex(m, '[aria-label="Hide details"]', 0)
    expect(m.text()).not.toContain('read the header')
    m.unmount()
  })

  test('test_child_approval_renders_under_its_child_in_the_parent_tree', () => {
    const m = mount(
      <RunTree
        {...base({ root: root([child('run-4f2b')]), approvals: [approval()] })}
        open={{}}
        onToggle={() => {}}
      />,
    )
    const block = m.q('.runs-detail[data-run=run-4f2b]')
    expect(block.querySelector('.runs-approval')).not.toBeNull()
    expect(block.querySelector('.u-agent')?.textContent).toBe('B')
    m.unmount()
  })

  test('test_approval_card_header_banner_button_order_and_failed_outcome', async () => {
    const m = mount(
      <RunTree
        {...base({ root: root([child('run-4f2b')]), approvals: [approval(), approval({ id: 'ap-2', state: 'approved', decided_by: 'operator', outcome: 'failed', error: 'disk full' })] })}
        open={{}}
        onToggle={() => {}}
        onDecide={() => Promise.resolve()}
      />,
    )
    expect(m.q('.runs-approval-requests').textContent).toBe('requests')
    expect(m.q('.runs-approval-ts').textContent).not.toBe('')
    const labels = m.all('.runs-approval-actions button').map((b) => b.textContent)
    expect(labels).toEqual(['Deny', 'Approve'])
    expect(document.body.textContent).toContain('1 request waiting. Calls block until you approve or deny.')
    expect(m.q('.runs-approval-settled .runs-approval-result').textContent).toContain('Approved, but the call failed')
    expect(m.q('.runs-approval-settled .runs-approval-result').textContent).toContain('disk full')
  })

  test('test_decide_disables_both_buttons_until_settled', async () => {
    let settle: (() => void) | null = null
    const onDecide = vi.fn(() => new Promise<void>((resolve) => { settle = resolve }))
    const m = mount(
      <RunTree {...base({ root: root([child('run-4f2b')]), approvals: [approval()] })} open={{}} onToggle={() => {}} onDecide={onDecide} />,
    )
    await m.click('.runs-approval-actions button:last-child')
    expect(onDecide).toHaveBeenCalledTimes(1)
    expect(onDecide).toHaveBeenCalledWith('ap-1', 'approve')
    expect(m.q('.runs-approval button').hasAttribute('disabled')).toBe(true)
    expect(m.all('.runs-approval button')[1].hasAttribute('disabled')).toBe(true)
    await act(async () => {
      settle?.()
    })
    expect(m.q('.runs-approval button').hasAttribute('disabled')).toBe(false)
    m.unmount()
  })

  test('test_decide_failure_reenables_and_shows_error', async () => {
    const onDecide = vi.fn(async () => {
      throw new Error('the server said no')
    })
    const m = mount(
      <RunTree {...base({ root: root([child('run-4f2b')]), approvals: [approval()] })} open={{}} onToggle={() => {}} onDecide={onDecide} />,
    )
    await m.click('.runs-approval-actions button:last-child')
    expect(m.q('.u-banner-err')).not.toBeUndefined()
    expect(m.text()).toContain('did not reach the server')
    expect(m.q('.runs-approval button').hasAttribute('disabled')).toBe(false)
    m.unmount()
  })

  test('test_approval_decided_elsewhere_closes_the_card', () => {
    const m = mount(
      <RunTree {...base({ root: root([child('run-4f2b')]), approvals: [approval({ state: 'approved' })] })} open={{}} onToggle={() => {}} />,
    )
    expect(m.all('.runs-approval button')).toHaveLength(0)
    expect(m.q('.runs-approval .u-mark').getAttribute('data-tip')).toBe('Approved')
    m.unmount()
  })

  test('test_run_id_and_install_only_in_tips', () => {
    const m = mount(
      <RunTree
        {...base({ root: root([child('run-4f2b', { install_id: 'inst-1' })]) })}
        open={{}}
        onToggle={() => {}}
      />,
    )
    expect(m.text()).not.toContain('run-4f2b')
    expect(m.text()).not.toContain('inst-1')
    const tips = m.all('[data-tip]').map((el) => el.getAttribute('data-tip') ?? '')
    expect(tips.some((t) => t.includes('run-4f2b'))).toBe(true)
    expect(tips.some((t) => t.includes('inst-1'))).toBe(true)
    m.unmount()
  })

  test('test_outside_agent_child_shows_headless_mark_with_tip', () => {
    const m = mount(
      <RunTree
        {...base({
          root: root([child('run-4f2b', { agent: 'claude-code', slot: '' })]),
          agents,
        })}
        open={{}}
        onToggle={() => {}}
      />,
    )
    const headless = m.q('.runs-headless')
    expect(headless.getAttribute('data-tip')).toBeTruthy()
    expect(headless.getAttribute('data-tip')?.length).toBeGreaterThan(0)
    m.unmount()
  })
})
