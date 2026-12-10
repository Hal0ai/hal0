// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { bankWho, toBankCounts, type BankRow, type MentalModel } from '../../../api/v2/memory'
import type { Agent } from '../../../api/v2/types'
import { BanksCard } from '../BanksCard'
import { MemoryView } from '../MemoryView'
import { OverviewTab } from '../OverviewTab'
import { BACKLOG_AT, buildIssues, type IssueInput } from '../issues'
import { COPY } from '../copy'

const bank = (over: Partial<BankRow> = {}): BankRow => ({
  id: 'hal0:shared',
  name: 'shared',
  kind: 'shared',
  agent: null,
  consolidation: true,
  memories: 10,
  last_result: null,
  waiting: 0,
  failed: 0,
  ...over,
})

const grants = (over: Partial<Agent['grants']> = {}): Agent['grants'] => ({
  slots: [],
  default_slot: '',
  shared: 'none',
  private_read: false,
  private_write: false,
  tools: [],
  may_run: [],
  ...over,
})
const agent = (name: string, g: Partial<Agent['grants']>): Agent => ({ name, kind: 'hermes-profile', created_at: '', grants: grants(g) }) as Agent

const noop = vi.fn()
const input = (over: Partial<IssueInput> = {}): IssueInput => ({
  engine: { enabled: true, reachable: true, version: '1' },
  banks: [bank()],
  models: [],
  running: null,
  retrying: false,
  refreshing: false,
  startEngine: noop,
  restartEngine: noop,
  retryFailed: noop,
  runBank: noop,
  retryConsolidation: noop,
  noModel: false,
  openModels: noop,
  refreshModels: noop,
  ...over,
})
const model = (over: Partial<MentalModel> = {}): MentalModel => ({ id: 'm1', name: 'Plan', bank: 'hal0:shared', question: 'q', content: 'c', tags: [], refreshed_at: null, stale: false, refresh_failed: false, written_from: null, ...over })

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

afterEach(() => vi.unstubAllGlobals())

describe('overview issues', () => {
  test('test_nothing_wrong_gives_no_issue_rows', () => {
    expect(buildIssues(input())).toEqual([])
  })

  test('test_failed_consolidation_row_runs_that_bank_again', () => {
    const retryConsolidation = vi.fn()
    const rows = buildIssues(input({ banks: [bank({ failed_consolidation: 2, failed: 2 })], retryConsolidation }))
    expect(rows).toHaveLength(1)
    expect(rows[0].tone).toBe('err')
    // The count is memories, not runs (#4579), and a retry is honest about repeating.
    expect(rows[0].title).toMatch(/^2 memories could not be consolidated in /)
    expect(rows[0].title).not.toMatch(/run/i)
    expect(rows[0].detail).toContain("often fails the same way: the model's answer exceeds the output limit")
    expect(rows[0].detail).not.toMatch(/runs? did not finish/)
    // One action with the count: recover the failed memories, then consolidate (#4586).
    expect(rows[0].actions[0].label).toBe('Retry 2 failed memories')
    rows[0].actions[0].onClick()
    expect(retryConsolidation).toHaveBeenCalledWith('hal0:shared')
  })

  test('test_no_memory_model_says_memory_is_waiting_and_links_to_models', () => {
    const openModels = vi.fn()
    const rows = buildIssues(input({ noModel: true, openModels }))
    expect(rows).toHaveLength(1)
    expect(rows[0].title).toBe('Memory is waiting for a memory model')
    expect(rows[0].detail).toMatch(/not use an agent’s model/)
    expect(rows[0].detail).not.toMatch(/falls? back/i)
    rows[0].actions[0].onClick()
    expect(openModels).toHaveBeenCalled()
  })

  test('test_failed_writes_row_retries_those_banks', () => {
    const retryFailed = vi.fn()
    const b = bank({ failed_operations: 3, failed: 3 })
    const rows = buildIssues(input({ banks: [b], retryFailed }))
    expect(rows[0].title).toBe('3 memories failed to store')
    rows[0].actions[0].onClick()
    expect(retryFailed).toHaveBeenCalledWith([b])
  })

  test('test_small_waiting_count_is_not_a_backlog_big_one_is', () => {
    expect(buildIssues(input({ banks: [bank({ waiting: BACKLOG_AT - 1 })] }))).toEqual([])
    const rows = buildIssues(input({ banks: [bank({ waiting: BACKLOG_AT })] }))
    expect(rows).toHaveLength(1)
    expect(rows[0].actions[0].label).toBe(COPY.action.restartMemory)
  })

  test('test_waiting_consolidation_backlog_offers_run_now', () => {
    const rows = buildIssues(input({ banks: [bank({ waiting: BACKLOG_AT, waiting_consolidation: BACKLOG_AT })] }))
    expect(rows).toHaveLength(1)
    expect(rows[0].actions[0].label).toBe(COPY.action.runNow)
  })

  test('test_stale_model_row_refreshes_it', () => {
    const refreshModels = vi.fn()
    const m = model({ stale: true })
    const rows = buildIssues(input({ models: [m, model({ id: 'm2' })], refreshModels }))
    expect(rows).toHaveLength(1)
    expect(rows[0].title).toBe('1 mental model is out of date')
    rows[0].actions[0].onClick()
    expect(refreshModels).toHaveBeenCalledWith([m])
  })

  test('test_stopped_engine_row_starts_memory', () => {
    const startEngine = vi.fn()
    const rows = buildIssues(input({ engine: { enabled: false, reachable: false, version: '1' }, startEngine }))
    expect(rows[0].title).toBe(COPY.text.engineStopped)
    rows[0].actions[0].onClick()
    expect(startEngine).toHaveBeenCalled()
  })

  test('test_counts_read_the_engines_stats_fields', () => {
    expect(toBankCounts({ pending_consolidation: 4, failed_consolidation: 1, last_consolidated_at: '2026-12-08T10:00:00Z' })).toMatchObject({
      waiting_consolidation: 4,
      failed_consolidation: 1,
      last_consolidated_at: '2026-12-08T10:00:00Z',
    })
  })
})

describe('bank grants', () => {
  const agents = [agent('hal0', { shared: 'write', private_read: true, private_write: true }), agent('scout', { shared: 'read' }), agent('off', {})]

  test('test_shared_bank_read_and_write_come_from_the_shared_grant', () => {
    expect(bankWho(agents, bank())).toEqual({ read: ['hal0', 'scout'], write: ['hal0'] })
  })

  test('test_private_bank_belongs_to_its_agent_and_its_private_grants', () => {
    expect(bankWho(agents, bank({ id: 'hal0:agent:hal0', kind: 'private', agent: 'hal0' }))).toEqual({ read: ['hal0'], write: ['hal0'] })
    expect(bankWho(agents, bank({ id: 'hal0:agent:scout', kind: 'private', agent: 'scout' }))).toEqual({ read: [], write: [] })
  })

  test('test_the_old_private_bank_has_no_owner', () => {
    expect(bankWho(agents, bank({ id: 'hal0:private', kind: 'private', agent: null }))).toEqual({ read: [], write: [] })
  })

  test('test_banks_card_has_read_write_consol_columns_and_a_footer_link', () => {
    const onOpenAgents = vi.fn()
    const m = mount(
      <BanksCard
        banks={[bank({ waiting: 2, failed: 1 }), bank({ id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0' })]}
        agents={agents}
        allOn={false}
        running={null}
        error={null}
        onToggle={noop}
        onToggleAll={noop}
        onRunNow={noop}
        onOpenMemories={noop}
        onEmptyBank={noop}
        onDeleteBank={noop}
        onOpenAgents={onOpenAgents}
      />,
    )
    const heads = m.all('.u-list-head [data-col]').map((e) => e.getAttribute('data-col'))
    expect(heads).toEqual(['state', 'bank', 'read', 'write', 'consol', 'memories', 'waiting', 'failed', 'actions'])
    expect(m.q('.mm-bank-lock')).toBeTruthy()
    expect(m.text()).toContain(COPY.text.banksFoot)
    const link = m.all('button').find((b) => b.textContent === COPY.action.openAgents) as HTMLElement
    link.click()
    expect(onOpenAgents).toHaveBeenCalled()
    m.unmount()
  })
})

describe('overview card', () => {
  const props = (over: Partial<Parameters<typeof OverviewTab>[0]> = {}) => ({
    banks: [bank({ memories: 61, waiting: 0, failed: 0 })],
    agents: [],
    issues: [],
    promoted: 0,
    engine: { enabled: true, reachable: true, version: '1' },
    running: null,
    error: null,
    onToggle: noop,
    onToggleAll: noop,
    onRunNow: noop,
    onOpenMemories: noop,
    onEmptyBank: noop,
    onDeleteBank: noop,
    onSeeBanks: noop,
    onSeePromoted: noop,
    onOpenAgents: noop,
    onOpenModels: noop,
    ...over,
  })

  test('test_status_card_shows_only_stats_a_route_serves', () => {
    const m = mount(<OverviewTab {...props()} />)
    const keys = m.all('.mm-vd-figs span').map((e) => e.textContent)
    expect(keys).toEqual([COPY.label.memoriesFig, COPY.label.waitingFig, COPY.label.failedFig, COPY.label.lastMergeFig])
    expect(m.text()).not.toContain('saved today')
    expect(m.q('.mm-vd-figs b').textContent).toBe('61')
    m.unmount()
  })

  test('test_mode_strip_is_light_until_a_bank_consolidates', () => {
    const light = mount(<OverviewTab {...props({ banks: [bank({ consolidation: false })] })} />)
    expect(light.text()).toContain(COPY.label.lightMode)
    light.unmount()
    const on = mount(<OverviewTab {...props()} />)
    expect(on.text()).toContain(COPY.label.consolMode)
    on.unmount()
  })

  test('test_new_box_keeps_the_whole_overview_with_zero_rows', () => {
    const m = mount(<OverviewTab {...props({ banks: [] })} />)
    expect(m.text()).toContain(COPY.text.subEmpty)
    expect(m.text()).toContain(COPY.text.noIssues)
    expect(m.text()).toContain(COPY.text.noBanks)
    expect(m.text()).toContain(COPY.text.banksFoot)
    expect(m.all('.mm-vd-figs b').map((e) => e.textContent)).toEqual(['0', '0', '0', expect.any(String)])
    m.unmount()
  })

  test('test_an_issue_row_runs_its_action', () => {
    const run = vi.fn()
    const m = mount(<OverviewTab {...props({ issues: [{ id: 'x', tone: 'warn', title: 'T', detail: 'D', actions: [{ key: 'a', label: 'Fix it', onClick: run }] }] })} />)
    expect(m.text()).toContain('1 thing needs a look')
    ;(m.all('.mm-iss button')[0] as HTMLElement).click()
    expect(run).toHaveBeenCalled()
    m.unmount()
  })
})

describe('overview tab badge', () => {
  test('test_badge_counts_issues_not_memories', async () => {
    const s = mockState()
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
        const url = new URL(String(input), 'http://box.example')
        const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
        const hit = resolveMock(String(init?.method ?? 'GET'), url.pathname + url.search, body, s)
        return new Response(JSON.stringify(hit ? hit.body : {}), { status: hit ? hit.status : 404, headers: { 'Content-Type': 'application/json' } })
      }),
    )
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    await settle()
    const tab = m.all('[role="tab"]').find((t) => t.textContent?.includes(COPY.tab.overview)) as HTMLElement
    expect(tab.textContent).toContain('1')
    expect(tab.textContent).not.toContain('128')
    expect(m.text()).toContain('1 mental model is out of date')
    m.unmount()
  })
})
