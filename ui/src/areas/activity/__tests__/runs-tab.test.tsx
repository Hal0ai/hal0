// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { RunsTab } from '../RunsTab'
import { stubEventSource, stubFetch, waitFor } from './helpers'
import type { Run, RunTreeNode } from '../../../api/v2/types'

const run = (over: Partial<Run>): Run => ({
  id: 'run-a', parent_id: null, root_id: 'run-a', agent: 'hal0', install_id: null, project: 'website', slot: 'agent',
  task: 'Tidy the landing page', writes: true, state: 'running', started_at: '2026-12-08T09:00:00Z', ended_at: null, rich: true,
  ...over,
})
const OLD = run({ id: 'run-old', root_id: 'run-old', task: 'Older job', started_at: '2026-12-08T08:00:00Z', state: 'done', ended_at: '2026-12-08T08:05:00Z' })
const NEW = run({ id: 'run-new', root_id: 'run-new', task: 'Newer job' })
const CHILD = run({ id: 'run-kid', parent_id: 'run-new', root_id: 'run-new', agent: 'builder', task: 'Child task', started_at: '2026-12-08T09:01:00Z' })
const TREE: RunTreeNode = { ...NEW, children: [CHILD] }
const MERGE = { state: 'needs-operator', reason: 'Asks first', diff_stat: '2 files, +4 -1', tests: 'green', files: [{ path: 'a.ts', added: 4, removed: 1, protected: false }] }
const PROJECTS = [{ slug: 'website', name: 'Website', path: '/x', default_agent: 'hal0', instructions: '', merge_mode: 'manual', judge_slot: null, protected_paths: [], test_command: null, network_lockdown: false }]
const APPROVAL = { id: 'ap-1', run_id: 'run-kid', root_run_id: 'run-new', agent: 'builder', summary: 'Write the page', tool: 'write_file', created_at: '2026-12-08T09:02:00Z', state: 'pending' }
const ROUTES = {
  '/api/runs': { runs: [OLD, NEW, CHILD] },
  '/api/runs/run-new/tree': TREE,
  '/api/runs/run-new/approvals': { approvals: [APPROVAL] },
  '/api/projects/website/runs/run-new/merge-request': MERGE,
  '/api/projects': PROJECTS,
  '/api/identity/agents': [],
}

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
  window.location.hash = ''
})

const mountRuns = async (id?: string, routes: Record<string, unknown> = ROUTES) => {
  restore.push(stubFetch(routes))
  restore.push(stubEventSource().restore)
  const m = mount(<RunsTab route={{ area: 'activity', tab: 'runs', id, params: {} }} />)
  await waitFor(() => m.all('.u-list[data-list=actruns] .u-list-row').length > 1 || m.all('.u-banner').length > 0)
  return m
}
const body = (m: ReturnType<typeof mount>) => m.all('.u-list[data-list=actruns] .u-list-row').filter((r) => !r.classList.contains('u-list-head'))

describe('activity runs tab', () => {
  test('test_root_runs_listed_newest_first', async () => {
    const m = await mountRuns()
    const rows = body(m)
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('Newer job')
    expect(rows[1].textContent).toContain('Older job')
    m.unmount()
  })

  test('test_route_id_expands_that_run', async () => {
    const m = await mountRuns('run-new')
    await waitFor(() => m.all('.u-list[data-list=run-tree] .u-list-row').length > 1)
    expect(m.text()).toContain('Child task')
    m.unmount()
  })

  test('test_expanded_run_shows_tree_and_merge', async () => {
    const m = await mountRuns()
    await act(async () => {
      body(m)[0].dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    await waitFor(() => m.text().includes('Child task') && m.all('.runs-merge-compact').length > 0)
    expect(m.text()).toContain('Write the page')
    m.unmount()
  })

  test('test_open_in_chat_sets_chat_route_with_session', async () => {
    const m = await mountRuns('run-new')
    await waitFor(() => m.all('button[aria-label="Open in Chat"]').length > 0)
    await m.click('button[aria-label="Open in Chat"]')
    expect(window.location.hash).toBe('#chat//run-new')
    m.unmount()
  })

  test('test_runs_route_missing_shows_unavailable_and_other_tabs_work', async () => {
    const m = await mountRuns(undefined, { '/api/identity/agents': [] })
    expect(m.all('.u-banner').length).toBeGreaterThan(0)
    expect(m.all('.u-list[data-list=actruns]')).toHaveLength(0)
    m.unmount()
  })
})
