// @vitest-environment happy-dom
import { act, useState } from 'react'
import { describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { MergeCard } from '../MergeCard'
import { useMergeActions, type MergeActions } from '../../../api/v2/projects'
import type { MergeMode, MergeView } from '../../../api/v2/types'

const needsOperator: MergeView = {
  state: 'needs-operator',
  reason: 'Protected path changed: deploy/site.conf. This always asks.',
  diff_stat: '2 files, +42 -7',
  tests: 'green',
  files: [
    { path: 'src/header.html', added: 30, removed: 5, protected: false },
    { path: 'deploy/site.conf', added: 12, removed: 2, protected: true },
  ],
}

const noTestCommand: MergeView = {
  ...needsOperator,
  reason: 'No test command is set, so the tests cannot be checked.',
  tests: 'none',
}

const fakeActions = (over: Partial<MergeActions> = {}): MergeActions => ({
  merge: async () => {},
  decline: async () => {},
  undo: async () => {},
  pending: false,
  error: null,
  ...over,
})

const card = (merge: MergeView, over: Partial<Parameters<typeof MergeCard>[0]> = {}) => (
  <MergeCard runId="run-1" merge={merge} mode="manual" target="main" actions={fakeActions()} {...over} />
)

const stubFetch = (status: number, body: unknown) => {
  const calls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      calls.push(String(url))
      return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
    }),
  )
  return calls
}

function RealHarness({ merge, mode = 'manual' }: { merge: MergeView; mode?: MergeMode }) {
  const actions = useMergeActions('run-1', 'proj', 'main', merge)
  return <MergeCard runId="run-1" merge={merge} mode={mode} target="main" actions={actions} />
}

function UndoHarness({ initial, settle }: { initial: MergeView; settle: { current: (() => void) | null } }) {
  const [merge, setMerge] = useState(initial)
  const actions = fakeActions({
    undo: () =>
      new Promise<void>((resolve) => {
        settle.current = () => {
          setMerge({ state: 'undone' })
          resolve()
        }
      }),
  })
  return <MergeCard runId="run-1" merge={merge} mode="manual" target="main" actions={actions} />
}

describe('MergeCard', () => {
  test('test_each_merge_state_renders_its_actions', () => {
    const cases: { merge: MergeView; buttons: string[] }[] = [
      { merge: needsOperator, buttons: ['Merge', 'Decline'] },
      { merge: { state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' }, buttons: ['Undo'] },
      { merge: { state: 'declined' }, buttons: ['Review again'] },
      { merge: { state: 'undone' }, buttons: ['Merge again'] },
      { merge: { state: 'denied', reason: 'The judge refused this change.' }, buttons: [] },
    ]
    for (const c of cases) {
      const m = mount(card(c.merge, { onReview: () => {} }))
      const labels = m.all('button').map((b) => b.textContent)
      expect(labels, c.merge.state).toEqual(c.buttons)
      m.unmount()
    }
  })

  test('test_protected_file_row_is_marked_and_reason_names_the_path', () => {
    const m = mount(card(needsOperator))
    const rows = m.all('.u-list-row[data-list=merge-files]').filter((r) => !r.classList.contains('u-list-head'))
    const protectedRow = rows.find((r) => r.querySelector('[data-col=path]')?.textContent?.includes('deploy/site.conf'))
    expect(protectedRow).toBeDefined()
    expect(protectedRow?.querySelector('.u-mark-warn')).not.toBeNull()
    expect(protectedRow?.querySelector('.u-mark-warn')?.getAttribute('data-tip')).toBeTruthy()
    expect(m.q('.u-banner').textContent).toContain('deploy/site.conf')
    m.unmount()
  })

  test('test_no_test_command_reason_is_shown_for_smart_and_auto', () => {
    for (const mode of ['smart', 'auto'] as MergeMode[]) {
      const m = mount(card(noTestCommand, { mode }))
      expect(m.q('.u-banner').textContent, mode).toContain('No test command is set')
      m.unmount()
    }
  })

  test('test_merge_click_twice_sends_one_request', async () => {
    const calls = stubFetch(200, { state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' })
    const m = mount(<RealHarness merge={needsOperator} />)
    const button = m.q('.runs-merge-actions button')
    await act(async () => {
      await Promise.all([button.click(), button.click()])
    })
    expect(calls.filter((c) => c.includes('/merge'))).toHaveLength(1)
    expect(calls.some((c) => c.includes('/api/projects/proj/runs/run-1/merge'))).toBe(true)
    m.unmount()
  })

  test('test_merge_failure_keeps_needs_operator_state_and_shows_error', async () => {
    stubFetch(500, { error: { code: 'server_error', message: 'the gate is closed' } })
    const m = mount(<RealHarness merge={needsOperator} />)
    await m.click('.runs-merge-actions button')
    expect(m.q('.u-banner-err')).not.toBeUndefined()
    expect(m.q('.u-list[data-list=merge-files]')).not.toBeUndefined()
    m.unmount()
  })

  test('test_undo_moves_to_undone_only_after_server_confirms', async () => {
    const settle = { current: null as (() => void) | null }
    const m = mount(<UndoHarness settle={settle} initial={{ state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' }} />)
    expect(m.q('.u-mark').getAttribute('data-tip')).toBe('Merged')
    await m.click('.runs-merge-actions button')
    expect(m.q('.u-mark').getAttribute('data-tip')).toBe('Merged')
    await act(async () => {
      settle.current?.()
    })
    expect(m.q('.u-mark').getAttribute('data-tip')).toBe('Undone')
    m.unmount()
  })

  test('test_undo_tag_only_in_tip', () => {
    const m = mount(card({ state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' }))
    expect(m.text()).not.toContain('hal0/undo-1')
    const tips = m.all('[data-tip]').map((el) => el.getAttribute('data-tip') ?? '')
    expect(tips.some((t) => t.includes('hal0/undo-1'))).toBe(true)
    m.unmount()
  })

  test('test_compact_is_one_row', () => {
    const m = mount(card(needsOperator, { compact: true }))
    expect(m.all('.runs-merge-compact')).toHaveLength(1)
    expect(m.all('.u-list')).toHaveLength(0)
    m.unmount()
  })
})
